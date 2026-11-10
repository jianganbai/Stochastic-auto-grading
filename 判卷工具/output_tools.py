"""Small controller-facing output helpers; no regrading or release approval.

prepare_plan(final_path, config=None, scope=None, overrides=None) creates a plan
only when absent; an existing plan must match the exact final.json byte hash.
render_one(...) and render_selected(run_dir, selected_ids=None, overrides=None)
render local output, returning status/error data and never changing final.json.
consistency_summary(...) recomputes only sums of final units and score arithmetic.
export_summary(...) returns {summary: [CSV rows], needs_human: [CSV rows]}.
write_csv(path, rows) is an explicit controller action, never called implicitly.

Batch overrides are {submission_id: {questions: ..., findings: ...}}. Final
records for summary helpers are an iterable of paths or mappings; mixed runs
are rejected. All output remains subject to the controller's visual QA.
"""
from __future__ import annotations

from decimal import Decimal
from pathlib import Path
import csv
import json
import os
import pymupdf as pdf

from feedback import (_read, _phase, check_feedback_scope, build_plan, build_feedback, verify_plan)
from records import load_config, score_total

NEEDS_HUMAN_FIELDS = ['submission_id', 'student_id', 'name', 'question_id',
                      'code', 'description', 'region_ids', 'image_paths']


def _atomic_json(path, value):
    from common import write_json
    write_json(path, value)


def _run_inputs(final_path, config=None, scope=None):
    final_path = Path(final_path).resolve()
    run = final_path.parent.parent.parent
    config = config if config is not None else run / 'snapshot/assignment.json'
    scope = scope if scope is not None else run / 'run_scope.json'
    return final_path, config, scope


def prepare_plan(final_path, config=None, scope=None, overrides=None):
    """Return and atomically save a bound display plan; never change final.json.

    Existing plans are verified before applying display overrides. No existing
    plan is silently regenerated on a stale hash. editorial_flags may be returned
    for controller editing, but render_one will refuse to display that language.
    """
    final_path, config, scope = _run_inputs(final_path, config, scope)
    check_feedback_scope(scope, _read(final_path)[0])
    plan_path = final_path.parent / 'feedback_plan.json'
    if plan_path.is_file():
        original = _read(plan_path)[0]
        plan = verify_plan(original, final_path, scope=scope, overrides=overrides)
        if plan != original:
            _atomic_json(plan_path, plan)
    else:
        plan = build_plan(final_path, config=config, scope=scope, overrides=overrides)
        _atomic_json(plan_path, plan)
    return plan


def render_one(final_path, config=None, environment=None, *, scope=None,
               overrides=None, target=None):
    """Render one local feedback PDF and previews; return its file metadata.

    This raises errors to the caller, and does not mark QA/final/publication.
    """
    final_path, config, scope = _run_inputs(final_path, config, scope)
    from publication import validate_current_final
    validate_current_final(final_path)
    run = final_path.parent.parent.parent
    environment = environment if environment is not None else run / 'snapshot/environment.json'
    record = _read(final_path)[0]
    report = consistency_summary([final_path], config)
    if report['issues']:
        raise ValueError('final arithmetic/binding is inconsistent: ' + '; '.join(
            i['description'] for i in report['issues']))
    plan = prepare_plan(final_path, config=config, scope=scope, overrides=overrides)
    target = Path(target) if target is not None else final_path.parent / 'feedback.pdf'
    result = build_feedback(final_path, target, config, environment, plan, scope=scope)
    with pdf.open(result) as document:
        pages = len(document)
    return {'submission_id': record['submission_id'], 'status': 'rendered',
            'phase': _phase(scope, record), 'feedback_pdf': result,
            'page_count': pages, 'plan_path': str(final_path.parent / 'feedback_plan.json'),
            'final_record_sha256': plan['final_record_sha256'],
            'qa_state': 'visual_review_required'}


def render_selected(run_dir, selected_ids=None, *, overrides=None):
    """Render a run or selected IDs, returning a status per ID and continuing errors.

    selected_ids=None selects existing ready/final records only. An explicit
    selected ID with no final.json or a blocked final is reported as an error.
    Nothing is written to run-level CSV, status.json, final.json, or qa.json.
    """
    run = Path(run_dir).resolve()
    scope = _read(run / 'run_scope.json')[0]
    if not scope['allow_feedback_generation']:
        raise ValueError('run_scope does not authorize feedback generation')
    _phase(scope)
    config, environment = run / 'snapshot/assignment.json', run / 'snapshot/environment.json'
    if selected_ids is None:
        paths = [p for p in sorted((run / 'submissions').glob('*/final.json'))
                 if _read(p)[0]['release']['state'] in {'ready', 'final'}]
    else:
        ids = list(selected_ids)
        if len(ids) != len(set(ids)) or any(Path(s).name != s or s in {'.', '..'} for s in ids):
            raise ValueError('selected_ids must be unique submission directory names')
        paths = [run / 'submissions' / sid / 'final.json' for sid in ids]
    maximum = scope['maximum_submissions']
    if maximum is not None and len(paths) > maximum:
        raise ValueError('selection exceeds run_scope maximum_submissions')
    results = []
    for final_path in paths:
        sid = final_path.parent.name
        try:
            results.append(render_one(final_path, config, environment, scope=scope,
                                      overrides=(overrides or {}).get(sid)))
        except Exception as error:
            results.append({'submission_id': sid, 'status': 'output_error',
                            'error': type(error).__name__ + ': ' + str(error)})
    return results


def _records(final_records):
    values = [_read(item) for item in final_records]
    bindings = {(r['assignment_id'], r['run_id']) for r, _, _ in values}
    if len(bindings) > 1:
        raise ValueError('summary cannot mix assignments or runs')
    ids = [r['submission_id'] for r, _, _ in values]
    if len(ids) != len(set(ids)):
        raise ValueError('duplicate submission_id in summary')
    return values


def consistency_summary(final_records, config):
    """Check final arithmetic/bindings, without replaying grading judgments.

    A consistent result does not certify independent review, mathematical
    correctness, source images, or visual output. Blocked records retain null
    scores; this helper does not infer a score from partial question units.
    """
    ctx = load_config(config)
    assignment = ctx.assignment
    records = _records(final_records)
    reports, all_issues = [], []
    for record, sha, path in records:
        sid, issues = record['submission_id'], []
        authorized_increase = False
        above_proposal = any(type(f.get('applied_units')) is int and f['applied_units'] > f['proposed_units']
                             and f['kind'] != 'missing_question' for q in record['questions'] for f in q['findings'])
        if above_proposal and path:
            # An increase is permitted only after exact current sidecar replay.
            # A mapping or edited applied_units alone is never sufficient.
            try:
                from publication import validate_current_final
                current, _ = validate_current_final(path)
                authorized_increase = current == record
            except (ValueError, OSError, KeyError):
                authorized_increase = False
        def issue(code, description, qid=''):
            issues.append({'submission_id': sid, 'question_id': qid,
                           'code': code, 'description': description})
        if record.get('stage') != 'final':
            issue('stage', 'Summary input is not a final-stage record.')
        if record['assignment_id'] != assignment['assignment_id']:
            issue('assignment_binding', 'Record assignment differs from configuration.')
        if record['config_sha256'] != ctx.config_sha256:
            issue('config_binding', 'Record configuration hash differs from the supplied configuration.')
        if record['rubric_sha256'] != assignment['rubric']['sha256']:
            issue('rubric_binding', 'Record rubric hash differs from configuration.')
        questions = record['questions']
        qids = [q['question_id'] for q in questions]
        if len(qids) != len(set(qids)) or set(qids) != set(assignment['question_ids']):
            issue('question_coverage', 'Final record question coverage is incomplete or duplicated.')
        ready = record['release']['state'] in {'ready', 'final'}
        if ready and record['identity']['status'] != 'confirmed':
            issue('unresolved_identity', 'Ready/final record still has unconfirmed identity.')
        all_final = True
        units = {}
        seen_findings = set()
        for question in questions:
            qid = question['question_id']
            if ready and any(u['score_relevant'] and not u['resolved']
                             for u in question.get('uncertainties', [])):
                issue('unresolved_uncertainty', 'Ready/final question still has score-relevant uncertainty.', qid)
            if ready and question.get('question_review_state') in {'pending', 'needs_human'}:
                issue('unresolved_question_review', 'Ready/final question review is unresolved.', qid)
            qunits = question['final_units']
            units[qid] = qunits
            if type(qunits) is not int or qunits < 0:
                all_final = False
                if ready:
                    issue('question_units', 'Ready/final question has no valid final units.', qid)
            elif qid not in assignment['scoring']['question_rules'] or qunits > assignment['scoring']['question_rules'][qid]['max_units']:
                issue('question_cap', 'Final question units exceed the configured limit.', qid)
            total_applied, complete = 0, True
            for finding in question['findings']:
                fid = finding['finding_id']
                if fid in seen_findings:
                    issue('duplicate_finding', 'Repeated finding_id: ' + fid, qid)
                seen_findings.add(fid)
                applied = finding['applied_units']
                if type(applied) is not int or applied < 0:
                    complete = False
                    if ready:
                        issue('applied_units', 'Finding lacks final applied_units: ' + fid, qid)
                else:
                    total_applied += applied
                    if applied > 0 and finding['review_state'] != 'confirmed':
                        issue('unconfirmed_deduction', 'Non-confirmed finding has positive units: ' + fid, qid)
                    if applied > finding['proposed_units'] and finding['kind'] != 'missing_question' and not authorized_increase:
                        issue('applied_above_proposal', 'Applied units exceed the recorded proposal: ' + fid, qid)
            if complete and type(qunits) is int and total_applied != qunits:
                issue('applied_sum', 'Sum of applied finding units differs from final question units.', qid)
        score, total = None, None
        if ready and all_final and set(units) == set(assignment['question_ids']):
            total = sum(units.values())
            try:
                score = format(score_total(ctx, units), 'f')
            except ValueError as error:
                issue('score_recompute', str(error))
            if record['release']['deduction_units'] != total:
                issue('total_units', 'Release deduction units differ from summed final question units.')
            try:
                equal_score = score is not None and Decimal(record['release']['score']) == Decimal(score)
            except (TypeError, ValueError, ArithmeticError):
                equal_score = False
            if not equal_score:
                issue('score', 'Release score differs from configured final-unit arithmetic.')
        elif not ready and (record['release']['score'] is not None or record['release']['deduction_units'] is not None):
            issue('blocked_score', 'Blocked/pending record must retain null score and total units.')
        reports.append({'submission_id': sid, 'release_state': record['release']['state'],
                        'final_record_sha256': sha, 'consistent': not issues,
                        'recomputed_score': score, 'recomputed_deduction_units': total,
                        'issues': issues})
        all_issues.extend(issues)
    return {'record_count': len(reports),
            'consistent_count': sum(r['consistent'] for r in reports),
            'records': reports, 'issues': all_issues,
            'check_scope': 'configuration binding and final-unit arithmetic only'}


def export_summary(final_records, config, *, scope=None):
    """Return CSV-ready row lists, leaving all run-level writes to the controller."""
    records = _records(final_records)
    ctx = load_config(config)
    check = consistency_summary([path or r for r, _, path in records], ctx)
    reports = {r['submission_id']: r for r in check['records']}
    phase = _phase(scope) if scope is not None else ctx.phase
    summaries, pending = [], []
    for record, sha, path in records:
        sid = record['submission_id']
        report = reports[sid]
        ready = record['release']['state'] in {'ready', 'final'} and report['consistent']
        row = {'assignment_id': record['assignment_id'], 'run_id': record['run_id'],
               'phase': phase, 'submission_id': sid,
               'student_id': record['identity']['student_id'] or '',
               'name': record['identity']['name'] or '',
               'release_state': record['release']['state'],
               'output_status': 'consistent' if report['consistent'] else 'consistency_error',
               'score': record['release']['score'] if ready else '',
               'deduction_units': record['release']['deduction_units'] if ready else '',
               'feedback_pdf': record['release'].get('feedback_pdf') or '',
               'final_record_sha256': sha}
        qmap = {q['question_id']: q for q in record['questions']}
        for qid in ctx.assignment['question_ids']:
            value = qmap.get(qid, {}).get('final_units')
            row['q' + qid + '_units'] = value if type(value) is int else ''
        summaries.append(row)
        regions = {r['region_id']: r for r in record['reading']['regions']}
        def add(code, description, qid='', region_ids=()):
            pending.append({'submission_id': sid, 'student_id': row['student_id'],
                            'name': row['name'], 'question_id': qid, 'code': code,
                            'description': description,
                            'region_ids': ';'.join(region_ids),
                            'image_paths': ';'.join(dict.fromkeys(
                                regions[r]['image_path'] for r in region_ids if r in regions))})
        for issue in report['issues']:
            add(issue['code'], issue['description'], issue['question_id'])
        if record['identity']['status'] != 'confirmed':
            add('identity', '学生身份仍待核对。')
        before = len(pending)
        for question in record['questions']:
            qid = question['question_id']
            for uncertainty in question['uncertainties']:
                if uncertainty['score_relevant'] and not uncertainty['resolved']:
                    add('uncertainty:' + uncertainty['uncertainty_id'], uncertainty['description'],
                        qid, uncertainty['region_ids'])
            for finding in question['findings']:
                if finding['review_state'] == 'needs_human' or (
                        finding['proposed_units'] > 0 and finding['review_state'] == 'unreviewed'):
                    add('finding:' + finding['finding_id'], finding['description'], qid, finding['region_ids'])
        if not ready and len(pending) == before and report['consistent']:
            add('release_pending', '记录尚未完成；最终分数保留为空。')
    summary_fields = list(summaries[0]) if summaries else [
        'assignment_id', 'run_id', 'phase', 'submission_id', 'student_id', 'name',
        'release_state', 'output_status', 'score', 'deduction_units',
        'feedback_pdf', 'final_record_sha256'] + ['q' + q + '_units' for q in ctx.assignment['question_ids']]
    return {'summary': summaries, 'needs_human': pending, 'consistency': check,
            'summary_fieldnames': summary_fields, 'needs_human_fieldnames': NEEDS_HUMAN_FIELDS.copy()}


def write_csv(path, rows, *, encoding='utf-8-sig', fieldnames=None):
    """Explicit caller-requested atomic CSV write; never invoked by export_summary."""
    rows = list(rows)
    fields = list(fieldnames or dict.fromkeys(key for row in rows for key in row))
    if not fields:
        raise ValueError('empty CSV needs explicit fieldnames')
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp')
    with temporary.open('w', encoding=encoding, newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    os.replace(temporary, path)
    return str(path)
