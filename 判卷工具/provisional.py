"""Explicit, unconfirmed predictions for canonical ``needs_human`` records.

``build_provisional(final_record, prediction_notes, config)`` is pure: it returns
``(provisional, question_entries)`` and raises ValidationError on invalid input.
It carries forward closed canonical question units and requires an explicit
total-unit prediction for every question whose canonical final_units is null.
It does not replay independent reviews, resolve uncertainties, or confirm scores.

Notes are JSON objects with ``questions`` containing question_id,
uncertainty_ids, predicted_final_units, reason, basis_cases,
question_for_teacher, evidence_images, teacher_confirmed=false, and optionally
possible_final_units. Optional top-level assignment/run/submission/hash bindings
are checked when present. Files use exact-byte hashes; mappings use the public
records.canonical_sha256 representation. Every result binds source, config,
rubric, final record and notes, including when notes have no input bindings.

Only an explicit controller call to ``export_questions(run_dir)`` writes files.
It reads ``submissions/*/final.json`` and adjacent ``prediction_notes.json``,
writes provisional.json plus run-level question_queue.json/待教师复核.md, and
returns exported/skipped/errors. It never writes canonical records or feedback.
"""
from __future__ import annotations

from copy import deepcopy
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
from typing import Mapping

from records import ValidationError, canonical_sha256, load_config, score_total, validate_schema


ROOT = Path(__file__).resolve().parents[1]
STUDENT_SCHEMA = ROOT / '判卷指南' / '通用' / 'schemas' / 'student_record.schema.json'


def _read(value):
    if isinstance(value, (str, Path)):
        path = Path(value)
        raw = path.read_bytes()
        data = json.loads(raw.decode('utf-8-sig'))
        sha = hashlib.sha256(raw).hexdigest()
        origin = str(path)
    elif isinstance(value, Mapping):
        data = deepcopy(dict(value))
        sha, origin = canonical_sha256(data), None
    else:
        raise ValidationError('expected a JSON object or JSON file path')
    if not isinstance(data, dict):
        raise ValidationError('expected a JSON object')
    return data, sha, origin


def _strings(value, label):
    if not isinstance(value, list) or any(not isinstance(v, str) or not v.strip() for v in value):
        raise ValidationError(label + ': expected a list of nonempty strings')
    if len(value) != len(set(value)):
        raise ValidationError(label + ': duplicate value')
    return value


def _units(value, maximum, label):
    if type(value) is not int or not 0 <= value <= maximum:
        raise ValidationError(label + ': expected an integer within the question cap')
    return value


def _confirmed_lower_bound(question, assignment):
    """Reproduce confirmed deductions' root grouping and cap, not new findings."""
    rule = assignment['scoring']['question_rules'][question['question_id']]
    findings = [f for f in question['findings'] if f['review_state'] == 'confirmed']
    if (question['answer_state'] == 'missing_confirmed'
            and any(f['kind'] == 'missing_question' for f in findings)):
        return min(rule['missing_units'], rule['max_units'])
    if assignment['scoring']['cascade_policy'] == 'root_once_per_question':
        roots = {}
        for finding in findings:
            root = finding['root_cause_id']
            roots[root] = max(roots.get(root, 0), finding['proposed_units'])
        units = sum(roots.values())
    else:
        units = sum(f['proposed_units'] for f in findings)
    return min(units, rule['max_units'])


def build_provisional(final_record, prediction_notes, config):
    """Return a separate, hash-bound prediction and its teacher question queue.

    ``confirmed_score`` remains null even when every predicted unit is explicit.
    Decimal score_total supplies all score arithmetic; JSON scores are strings.
    This validates schema/bindings/arithmetic, not the grading judgments asserted
    by the canonical final record or the mathematical basis of the prediction.
    """
    ctx = load_config(config)
    record, final_sha, final_path = _read(final_record)
    notes, notes_sha, notes_path = _read(prediction_notes)
    validate_schema(record, STUDENT_SCHEMA)
    assignment = ctx.assignment
    if record['stage'] != 'final' or record['release']['state'] != 'needs_human':
        raise ValidationError('prediction input must be a final-stage needs_human record')
    if record['release']['score'] is not None or record['release']['deduction_units'] is not None:
        raise ValidationError('needs_human canonical score and total units must remain null')
    expected = {'assignment_id': assignment['assignment_id'],
                'run_id': record['run_id'], 'submission_id': record['submission_id'],
                'source_sha256': record['source']['sha256'],
                'config_sha256': ctx.config_sha256,
                'rubric_sha256': assignment['rubric']['sha256'],
                'final_record_sha256': final_sha}
    for key in ('assignment_id', 'config_sha256', 'rubric_sha256'):
        if record[key] != expected[key]:
            raise ValidationError('final record ' + key + ' binding mismatch')
    for key, value in expected.items():
        if key in notes and notes[key] != value:
            raise ValidationError('prediction notes ' + key + ' binding mismatch')
    if 'teacher_confirmed' in notes and notes['teacher_confirmed'] is not False:
        raise ValidationError('prediction notes cannot assert teacher confirmation')

    qids = assignment['question_ids']
    questions = {q['question_id']: q for q in record['questions']}
    if len(questions) != len(record['questions']) or set(questions) != set(qids):
        raise ValidationError('final record question coverage is incomplete or duplicated')
    note_questions = notes.get('questions')
    if not isinstance(note_questions, list):
        raise ValidationError('prediction notes require a questions list')
    nmap = {}
    for note in note_questions:
        if not isinstance(note, dict) or not isinstance(note.get('question_id'), str):
            raise ValidationError('prediction question requires a question_id')
        qid = note['question_id']
        if qid not in questions or qid in nmap:
            raise ValidationError(qid + ': unknown or duplicate prediction question')
        if note.get('teacher_confirmed') is not False:
            raise ValidationError(qid + ': prediction notes require teacher_confirmed=false')
        nmap[qid] = note

    units_by_question, summaries, pending_notes = {}, [], []
    for qid in qids:
        question = questions[qid]
        maximum = assignment['scoring']['question_rules'][qid]['max_units']
        lower = _confirmed_lower_bound(question, assignment)
        closed_units = question['final_units']
        note = nmap.get(qid)
        if closed_units is not None:
            units = _units(closed_units, maximum, qid + ' canonical final_units')
            if units < lower:
                raise ValidationError(qid + ': canonical units are below confirmed deductions')
            # A note can repeat a closed question, but its predicted units never
            # replace the canonical units or create a pending teacher question.
            source = 'canonical_final'
        else:
            if note is None:
                raise ValidationError(qid + ': null final_units requires an explicit prediction')
            required = {'uncertainty_ids', 'predicted_final_units', 'reason', 'basis_cases',
                        'question_for_teacher', 'evidence_images', 'teacher_confirmed'}
            if required - set(note):
                raise ValidationError(qid + ': missing prediction fields ' + ', '.join(sorted(required - set(note))))
            if note['teacher_confirmed'] is not False:
                raise ValidationError(qid + ': prediction cannot assert teacher confirmation')
            units = _units(note['predicted_final_units'], maximum, qid + ' predicted_final_units')
            if units < lower:
                raise ValidationError(qid + ': prediction is below confirmed deductions lower bound ' + str(lower))
            for field in ('reason', 'question_for_teacher'):
                if not isinstance(note[field], str) or not note[field].strip():
                    raise ValidationError(qid + ': ' + field + ' must be nonempty text')
            _strings(note['uncertainty_ids'], qid + ' uncertainty_ids')
            _strings(note['evidence_images'], qid + ' evidence_images')
            cases = note['basis_cases']
            if not isinstance(cases, list) or any(
                    not (isinstance(c, str) and c.strip()) and not (isinstance(c, dict) and c)
                    for c in cases):
                raise ValidationError(qid + ': basis_cases must be a list of text or reference objects')
            known = {u['uncertainty_id'] for u in question['uncertainties']}
            # finalizer-generated tool:* entries are workflow barriers derived
            # from the underlying questions, not additional teacher questions.
            # Keep their metadata below while requiring every real unresolved UID.
            unresolved = {u['uncertainty_id'] for u in question['uncertainties']
                          if u['score_relevant'] and not u['resolved']
                          and not u['uncertainty_id'].startswith('tool:')}
            declared = set(note['uncertainty_ids'])
            if not declared <= known or not unresolved <= declared:
                raise ValidationError(qid + ': uncertainty_ids must cover all real unresolved score-relevant uncertainties and reference known IDs')
            possible = note.get('possible_final_units', [])
            if not isinstance(possible, list):
                raise ValidationError(qid + ': possible_final_units must be a unique integer list')
            for value in possible:
                _units(value, maximum, qid + ' possible_final_units')
                if value < lower:
                    raise ValidationError(qid + ': possible units are below confirmed deductions lower bound')
            if len(possible) != len(set(possible)):
                raise ValidationError(qid + ': duplicate possible_final_units')
            pending_notes.append((qid, question, note, lower))
            source = 'explicit_prediction'
        units_by_question[qid] = units
        summaries.append({'question_id': qid, 'canonical_final_units': closed_units,
                          'predicted_final_units': units, 'unit_source': source,
                          'confirmed_units_lower_bound': lower})

    predicted_score = score_total(ctx, units_by_question)
    bindings = {**expected, 'prediction_notes_sha256': notes_sha}
    regions = {r['region_id']: r for r in record['reading']['regions']}
    if len(regions) != len(record['reading']['regions']):
        raise ValidationError('duplicate evidence region_id')
    queue = []
    for qid, question, note, lower in pending_notes:
        if not set(question['region_ids']) <= set(regions):
            raise ValidationError(qid + ': unknown evidence region_id')
        qregions = [regions[rid] for rid in question['region_ids']]
        evidence = list(dict.fromkeys(note['evidence_images'] + [r['image_path'] for r in qregions]))
        alternatives = []
        for candidate in dict.fromkeys([note['predicted_final_units']] + note.get('possible_final_units', [])):
            alternate_units = {**units_by_question, qid: candidate}
            alternatives.append({'final_units': candidate,
                                 'score_difference': format(score_total(ctx, alternate_units) - predicted_score, 'f')})
        queue.append({**bindings, 'status': 'provisional', 'teacher_confirmed': False,
                      'student_id': record['identity']['student_id'], 'name': record['identity']['name'],
                      'question_id': qid, 'uncertainty_ids': deepcopy(note['uncertainty_ids']),
                      'workflow_barriers': [deepcopy(u) for u in question['uncertainties']
                                            if u['uncertainty_id'].startswith('tool:')],
                      'page_numbers': sorted({r['page_no'] for r in qregions}),
                      'evidence_images': evidence, 'source_path': record['source']['path'],
                      'predicted_final_units': note['predicted_final_units'],
                      'confirmed_units_lower_bound': lower,
                      'predicted_deduction': format(Decimal(assignment['scoring']['unit_value']) * note['predicted_final_units'], 'f'),
                      'reason': note['reason'], 'basis_cases': deepcopy(note['basis_cases']),
                      'question_for_teacher': note['question_for_teacher'],
                      'possible_final_units': deepcopy(note.get('possible_final_units', [])),
                      'possible_score_differences': alternatives,
                      'confirmed_score': None, 'predicted_score': format(predicted_score, 'f')})
    provisional = {**bindings, 'schema_version': '1.0', 'status': 'provisional',
                   'teacher_confirmed': False, 'identity': deepcopy(record['identity']),
                   'source': deepcopy(record['source']), 'canonical_release_state': 'needs_human',
                   'final_record_path': final_path, 'prediction_notes_path': notes_path,
                   'confirmed_score': None, 'predicted_score': format(predicted_score, 'f'),
                   'predicted_deduction_units': sum(units_by_question.values()),
                   'questions': summaries, 'pending_questions': deepcopy(queue)}
    return provisional, queue


def _atomic_text(path, value):
    path = Path(path)
    temporary = path.with_name(path.name + '.tmp')
    try:
        temporary.write_text(value, encoding='utf-8')
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def _atomic_json(path, value):
    _atomic_text(path, json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + '\n')


def _text(value):
    return str(value if value is not None else '').replace('\n', ' ').replace('\r', ' ').replace('|', '\\|')


def _image_link(value, run):
    path = Path(value)
    if not path.is_absolute():
        path = ROOT / path
    try:
        relative = os.path.relpath(path, run).replace('\\', '/')
    except ValueError:  # An explicitly supplied image can be on another drive.
        relative = path.as_posix()
    # Angle brackets preserve spaces; percent escapes prevent Markdown delimiters.
    target = relative.replace('%', '%25').replace('<', '%3C').replace('>', '%3E')
    label = _text(Path(value).name).replace('[', '\\[').replace(']', '\\]')
    return '[' + label + '](<' + target + '>)'


def _review_markdown(run, exported, queue, skipped, errors):
    if not queue and not skipped and not errors:
        return '# 待教师复核\n\n当前没有待教师复核项目。既往预测与教师裁定保留在历史记录中。\n'
    lines = ['# 待教师复核', '',
             '以下均为预测，尚未经教师确认。confirmed_score 保持为空；canonical final.json 保持 needs_human。',
             '预测不属于正式成绩，本文件不生成学生反馈。', '',
             f'已生成预测记录：{len(exported)}；待问条目：{len(queue)}；未生成预测：{len(skipped) + len(errors)}。', '',
             '| 姓名 / 学号 | 题 / 页 | 原图 | 预测扣分及理由 | 待问点 | 可能分数差值 |',
             '| --- | --- | --- | --- | --- | --- |']
    for item in queue:
        who = _text(item['name'] or item['submission_id']) + ' / ' + _text(item['student_id'])
        where = _text(item['question_id']) + ' / ' + (','.join(map(str, item['page_numbers'])) or '页码未列出')
        images = '<br>'.join(_image_link(p, run) for p in item['evidence_images']) or '未列出图像'
        prediction = (f"扣 {item['predicted_final_units']} 单位（{item['predicted_deduction']} 分）；"
                      + _text(item['reason']) + '；预测总分 ' + item['predicted_score'])
        if item['basis_cases']:
            prediction += '<br>依据：' + _text(json.dumps(item['basis_cases'], ensure_ascii=False))
        differences = '；'.join(str(d['final_units']) + ' 单位 → '
                                + ('+' if Decimal(d['score_difference']) > 0 else '')
                                + d['score_difference'] + ' 分'
                                for d in item['possible_score_differences'])
        if not item['possible_final_units']:
            differences = '未列出其他可能值；当前预测差值 0 分'
        lines.append('| ' + ' | '.join([who, where, images, prediction,
                                      _text(item['question_for_teacher']), differences]) + ' |')
    lines += ['', '差值表示仅改变该题、其他题保持当前预测时，总分相对预测总分的变化（含最低分限制）。', '']
    if skipped or errors:
        lines += ['## 未能生成预测', '', '| 提交 | 状态 | 原因 |', '| --- | --- | --- |']
        for item in skipped + errors:
            lines.append('| ' + _text(item['submission_id']) + ' | ' + _text(item['status'])
                         + ' | ' + _text(item['error']) + ' |')
        lines += ['', '这些提交未被补填默认单位；如存在旧 provisional.json，应核对其绑定 hash 后再使用。', '']
    return '\n'.join(lines)


def export_questions(run_dir):
    """Explicitly export predictions and a review queue; return all per-file errors.

    Adjacent notes must be named prediction_notes.json. Missing/invalid notes
    never receive default predictions. Ready/final records are left out. Existing
    obsolete provisional files are not deleted; current queue and returned errors
    identify files for which no fresh prediction was exported.
    """
    run = Path(run_dir).resolve()
    config = run / 'snapshot' / 'assignment.json'
    exported, skipped, errors, queue = [], [], [], []
    run_id, source_run_id = run.name, None
    try:
        ctx = load_config(config)
    except Exception as error:
        return {'run_id': run_id, 'exported': [], 'skipped': [], 'errors': [
            {'submission_id': '', 'status': 'config_error',
             'error': type(error).__name__ + ': ' + str(error)}], 'questions': []}
    for final_path in sorted((run / 'submissions').glob('*/final.json')):
        sid = final_path.parent.name
        try:
            if not final_path.resolve().is_relative_to(run):
                raise ValidationError('submission resolves outside the run directory')
            record = _read(final_path)[0]
            if record.get('release', {}).get('state') != 'needs_human':
                continue
            if record.get('submission_id') != sid:
                raise ValidationError('submission_id differs from submission directory name')
            notes_path = final_path.parent / 'prediction_notes.json'
            if not notes_path.is_file():
                skipped.append({'submission_id': sid, 'status': 'missing_prediction_notes',
                                'error': '显式预测文件 prediction_notes.json 缺失，未生成预测。'})
                continue
            if not notes_path.resolve().is_relative_to(run):
                raise ValidationError('prediction notes resolve outside the run directory')
            provisional, entries = build_provisional(final_path, notes_path, ctx)
            if source_run_id is not None and provisional['run_id'] != source_run_id:
                raise ValidationError('question export cannot mix run IDs')
            target = final_path.parent / 'provisional.json'
            if not target.resolve().is_relative_to(run):
                raise ValidationError('provisional target resolves outside the run directory')
            _atomic_json(target, provisional)
            run_id = source_run_id = provisional['run_id']
            exported.append({'submission_id': sid, 'status': 'provisional',
                             'teacher_confirmed': False, 'confirmed_score': None,
                             'predicted_score': provisional['predicted_score'],
                             'provisional_path': str(target),
                             'final_record_sha256': provisional['final_record_sha256'],
                             'prediction_notes_sha256': provisional['prediction_notes_sha256']})
            queue.extend(entries)
        except Exception as error:
            errors.append({'submission_id': sid, 'status': 'prediction_error',
                           'error': type(error).__name__ + ': ' + str(error)})
    result = {'status': 'provisional', 'teacher_confirmed': False,
              'assignment_id': ctx.assignment['assignment_id'], 'run_id': run_id,
              'config_sha256': ctx.config_sha256,
              'rubric_sha256': ctx.assignment['rubric']['sha256'],
              'exported': exported, 'skipped': skipped, 'errors': errors, 'questions': queue}
    for target, value in [(run / 'question_queue.json',
                           json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + '\n'),
                          (run / '待教师复核.md',
                           _review_markdown(run, exported, queue, skipped, errors))]:
        try:
            _atomic_text(target, value)
        except Exception as error:
            errors.append({'submission_id': '', 'status': 'export_error',
                           'error': str(target) + ': ' + type(error).__name__ + ': ' + str(error)})
    return result
