"""Bound rendering, mechanical/visual QA and resumable local delivery.

Publication uses immutable version directories plus one atomic current.json
pointer. It never mutates the mathematical final.json to update a release flag.
"""
from pathlib import Path
import csv
import hashlib
import io
import json
import re
import uuid
import os
from urllib.parse import quote

import pymupdf as pdf
from PIL import Image
import records
from feedback import build_plan, verify_plan
from output_tools import render_one
from runfiles import load_run, recompute, review_paths, require_selection
from common import ROOT, read, sha, rel, resolve, verify_binding, binding, write_json, write_bytes, archive, now, safe_id


def validate_current_final(path):
    path = resolve(path)
    folder, run = path.parent, path.parent.parent.parent
    _, ctx, entries = load_run(run)
    if not any(e['submission_id'] == folder.name for e in entries):
        raise ValueError('final is not in manifest')
    selected = require_selection(run, ctx, entries)
    expected, state, dependencies = recompute(folder, ctx, selected)
    if expected is None or state not in {'ready', 'final'}:
        raise ValueError('mathematical/quality stages not closed: ' + state)
    stored = records.validate_record(path, ctx, initial=folder / 'initial.json', reviews=review_paths(folder),
                                     rulings=folder / 'teacher_rulings.json' if (folder / 'teacher_rulings.json').exists() else None)
    ledger = read(folder / 'final_dependencies.json')
    verify_binding(ledger['bindings'])
    if ledger['final_sha256'] != sha(path) or set(ledger['bindings']) != {rel(p) for p in dependencies}:
        raise ValueError('stale final dependency ledger; run finalize')
    return stored, ctx


def render_run(run_path, selected_ids=None, *, refresh=False):
    run, _, entries = load_run(run_path)
    ids = set(selected_ids) if selected_ids else {e['submission_id'] for e in entries}
    if not ids <= {e['submission_id'] for e in entries}:
        raise ValueError('unknown selected submission')
    results = []
    for entry in entries:
        sid = entry['submission_id']
        if sid not in ids:
            continue
        folder = resolve(entry['output_dir'])
        try:
            final = folder / 'final.json'
            validate_current_final(final)
            overrides = read(folder / 'display_overrides.json') if (folder / 'display_overrides.json').exists() else None
            if refresh:
                for name in ('feedback_plan.json', 'feedback.pdf', 'qa.json', 'feedback_layout.json'):
                    archive(folder / name)
                write_json(folder / 'feedback_plan.json', build_plan(final, config=run / 'snapshot/assignment.json',
                           scope=run / 'run_scope.json', overrides=overrides))
            results.append(render_one(final, overrides=overrides))
        except Exception as exc:
            results.append({'submission_id': sid, 'state': 'output_error', 'error': type(exc).__name__ + ': ' + str(exc)})
    return results


def inspect_output(folder):
    folder = resolve(folder)
    record, ctx = validate_current_final(folder / 'final.json')
    run = folder.parent.parent
    plan = read(folder / 'feedback_plan.json')
    verify_plan(plan, folder / 'final.json', scope=run / 'run_scope.json')
    layout = read(folder / 'feedback_layout.json')
    visible = {f['finding_id']: f for q in record['questions'] for f in q['findings'] if f['review_state'] == 'confirmed'}
    if {f['finding_id'] for f in layout['findings']} != set(visible) or set(plan['findings']) != set(visible):
        raise ValueError('observation/finding/feedback coverage mismatch')
    dependencies = [folder / leaf for leaf in ('final.json', 'final_dependencies.json', 'feedback_plan.json',
                    'feedback_layout.json', 'feedback.pdf')]
    issues, texts, embedded, viewed = [], [], set(), []
    with pdf.open(folder / 'feedback.pdf') as doc:
        count = len(doc)
        for n, page in enumerate(doc, 1):
            texts.append(page.get_text())
            ip = folder / 'feedback_preview' / f'page-{n:04}.png'
            zoom = 1800 / max(page.rect.width, page.rect.height)
            pix = page.get_pixmap(matrix=pdf.Matrix(zoom, zoom), alpha=False)
            with Image.open(ip) as image:
                if image.convert('RGB').tobytes() != pix.samples:
                    issues.append('preview does not match PDF page ' + str(n))
            dependencies.append(ip)
            viewed.append({'page': n, 'path': rel(ip), 'sha256': sha(ip)})
            if any(link.get('uri') or link.get('file') for link in page.get_links()):
                issues.append('external link in student PDF')
            for item in page.get_image_info():
                if item['bbox'][0] < -1 or item['bbox'][1] < -1 or item['bbox'][2] > page.rect.width + 1 or item['bbox'][3] > page.rect.height - 16:
                    issues.append('image outside usable page area')
            for image in page.get_images(full=True):
                pm = pdf.Pixmap(doc, image[0])
                if pm.colorspace.n != 3:
                    pm = pdf.Pixmap(pdf.csRGB, pm)
                embedded.add(hashlib.sha256(pm.samples).hexdigest())
    text = ''.join(texts)
    compact = ''.join(text.split())
    cjk = lambda s: ''.join(re.findall(r'[\u4e00-\u9fff]', s))
    if record['identity']['name'] not in text or record['identity']['student_id'] not in text or record['release']['score'] not in text:
        issues.append('identity/score missing in PDF')
    if re.search(r'评分依据|教师|裁定|复核|初判|原文件|按记录|本项为建议', text):
        issues.append('internal wording in PDF')
    if ctx.phase == 'calibration' and '校准草稿' not in text:
        issues.append('draft marker missing')
    if ctx.phase == 'production' and '校准草稿' in text:
        issues.append('production PDF is marked calibration')
    for item in layout['findings']:
        finding = visible[item['finding_id']]
        if item['applied_units'] != finding['applied_units'] or ''.join(item['heading'].split()) not in compact:
            issues.append('wrong displayed deduction: ' + item['finding_id'])
        if item['kind'] != 'missing_question' and not item['figure_labels']:
            issues.append('error screenshot missing')
        if item['finding_id'] in text:
            issues.append('internal finding ID leaked')
        for field in ('description', 'impact', 'correction'):
            expected = cjk(plan['findings'][item['finding_id']][field])
            if len(expected) >= 5 and expected not in cjk(text):
                issues.append('feedback body missing: ' + item['finding_id'] + '.' + field)
        if finding['applied_units'] == 0 and '不扣分' not in item['heading']:
            issues.append('zero-unit error not labeled')
    for figure in layout['figures']:
        ip = folder / figure['name']
        if sha(ip) != figure['image_sha256'] or sha(resolve(figure['source_page'])) != figure['source_page_sha256']:
            issues.append('source/crop image changed')
        with Image.open(ip) as image:
            if hashlib.sha256(image.convert('RGB').tobytes()).hexdigest() not in embedded:
                issues.append('declared evidence not embedded in PDF')
        if figure['label'] not in compact:
            issues.append('figure reference missing')
        dependencies += [ip, resolve(figure['source_page'])]
    return {'submission_id': record['submission_id'], 'phase': ctx.phase, 'page_count': count,
            'score': record['release']['score'], 'issues': issues, 'bindings': binding(list(dict.fromkeys(dependencies))),
            'preview_pages': viewed, 'all_pages_actually_viewed': False, 'scope': 'mechanical checks only'}


def accept_qa(folder, reviewer, attest, visual_issues=None):
    if not attest or not reviewer.strip():
        raise ValueError('actual full-page viewing and a named reviewer are required')
    result = inspect_output(folder)
    result['issues'] += visual_issues or []
    result.update(reviewed_by=reviewer, reviewed_at=now(), all_pages_actually_viewed=True,
                  scope='named reviewer attests actual receipt/inspection of every current preview page',
                  status='passed' if not result['issues'] else 'failed')
    archive(resolve(folder) / 'qa.json')
    write_json(resolve(folder) / 'qa.json', result)
    return result


def release(run_path, selected_ids=None, *, write=False, transaction=None):
    run, ctx, entries = load_run(run_path)
    require_selection(run, ctx, entries)
    ids = set(selected_ids) if selected_ids else {e['submission_id'] for e in entries}
    if not ids <= {e['submission_id'] for e in entries}:
        raise ValueError('unknown publication selection')
    chosen, deps, names = [], [run / 'clean_review_selection.json', run / 'snapshot_manifest.json'], set()
    for entry in entries:
        if entry['submission_id'] not in ids:
            continue
        folder = resolve(entry['output_dir'])
        record, _ = validate_current_final(folder / 'final.json')
        qa = read(folder / 'qa.json')
        verify_binding(qa['bindings'])
        current = inspect_output(folder)
        if qa.get('status') != 'passed' or qa.get('all_pages_actually_viewed') is not True or qa.get('issues') or current['issues'] or qa['bindings'] != current['bindings']:
            raise ValueError('current passing visual QA required: ' + entry['submission_id'])
        safe_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', record['identity']['student_id'] + '_' + record['identity']['name'])[:100]
        name = safe_name + '_' + entry['submission_id'] + '_反馈.pdf'
        if name in names:
            raise ValueError('duplicate delivery filename')
        names.add(name)
        chosen.append({'submission_id': entry['submission_id'], 'name': record['identity']['name'],
                       'student_id': record['identity']['student_id'], 'score': record['release']['score'],
                       'source_pdf': rel(folder / 'feedback.pdf'), 'filename': name, 'sha256': sha(folder / 'feedback.pdf')})
        deps += [folder / 'qa.json', folder / 'final_dependencies.json'] + [resolve(p) for p in qa['bindings']]
    if not chosen:
        raise ValueError('nothing selected')
    if not write:
        return {'write': False, 'eligible': len(chosen), 'phase': ctx.phase, 'scope': 'local delivery only'}
    tx = safe_id(transaction) if transaction else 'release-' + uuid.uuid4().hex[:16]
    parent = ROOT / 'output' / ctx.assignment['assignment_id'] / run.name / ('calibration' if ctx.phase == 'calibration' else 'production')
    staging, committed = parent / ('.staging-' + tx), parent / tx
    planned = {'transaction': tx, 'run': rel(run), 'phase': ctx.phase, 'bindings': binding(list(dict.fromkeys(deps))), 'students': chosen}
    if committed.exists():
        manifest = read(committed / 'release.json')
        if manifest['plan'] != planned:
            raise ValueError('transaction exists for different inputs')
        verify_binding(manifest['files'])
    else:
        staging.mkdir(parents=True, exist_ok=True)
        write_json(staging / 'transaction.json', planned, immutable=True)
        verify_binding(planned['bindings'])
        for student in chosen:
            data = resolve(student['source_pdf']).read_bytes()
            if hashlib.sha256(data).hexdigest() != student['sha256']:
                raise ValueError('PDF changed during publication')
            write_bytes(staging / student['filename'], data, immutable=True)
        lines = ['# ' + ('校准反馈（草稿）' if ctx.phase == 'calibration' else '学生反馈'), '',
                 '| 学号 | 姓名 | 得分 | PDF |', '| --- | --- | --- | --- |']
        for s in chosen:
            clean = lambda value: str(value).replace('|', '\\|').replace('\n', ' ')
            lines.append('| ' + ' | '.join([clean(s['student_id']), clean(s['name']), s['score'], '[反馈](' + quote(s['filename']) + ')']) + ' |')
        write_bytes(staging / 'index.md', ('\n'.join(lines) + '\n').encode('utf-8'))
        stream = io.StringIO(newline='')
        writer = csv.DictWriter(stream, fieldnames=['submission_id', 'student_id', 'name', 'score', 'filename'])
        writer.writeheader()
        writer.writerows({k: s[k] for k in writer.fieldnames} for s in chosen)
        write_bytes(staging / 'summary.csv', stream.getvalue().encode('utf-8-sig'))
        # A retry must enumerate the same payload after release.json exists.
        payload_names = {'transaction.json', 'index.md', 'summary.csv'} | {s['filename'] for s in chosen}
        if {p.name for p in staging.iterdir()} - payload_names - {'release.json'}:
            raise ValueError('unexpected file in publication staging directory')
        payload = {rel(committed / name): sha(staging / name) for name in sorted(payload_names)}
        write_json(staging / 'release.json', {'state': 'local_delivery_checked', 'plan': planned, 'files': payload}, immutable=True)
        verify_binding(planned['bindings'])
        os.replace(staging, committed)
    verify_binding(planned['bindings'])
    write_json(parent / 'current.json', {'transaction': tx, 'directory': rel(committed),
               'release_sha256': sha(committed / 'release.json'), 'phase': ctx.phase})
    return {'write': True, 'transaction': tx, 'students': len(chosen), 'directory': rel(committed),
            'resume': 'repeat with the same --transaction if interrupted', 'external_messages_sent': 0}
