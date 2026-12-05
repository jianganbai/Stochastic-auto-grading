"""Bound rendering, mechanical/visual QA and resumable local delivery.

Publication uses immutable version directories plus one atomic current.json
pointer. It never mutates the mathematical final.json to update a release flag.
"""
from pathlib import Path
from copy import deepcopy
import csv
import hashlib
import io
import json
import re
import uuid
import os
import sys
from urllib.parse import quote

import pymupdf as pdf
from PIL import Image
import records
from feedback import DRAFT, build_plan, verify_plan
from output_tools import render_one
from runfiles import load_run, recompute, review_paths, require_selection
from common import ROOT, read, sha, rel, resolve, verify_binding, binding, write_json, write_bytes, archive, now, safe_id
from decision_inputs import capture_policy, merge_bindings, policy_members, read_bound, subject_members


class ValidationSession:
    """A single-call validation context; never retained across operations.

    Shared rules and the deterministic sample are validated once. Student-local
    evidence remains independently checked, and all captured bytes are checked
    again before a release can commit or update its current pointer.
    """
    def __init__(self, run_path):
        root = resolve(run_path)
        manifest_path = root / 'snapshot_manifest.json'
        manifest, manifest_digest = read_bound(manifest_path)
        self.loaded = load_run(run_path)
        self.run, self.ctx, self.entries = self.loaded
        selection_path = self.run / 'clean_review_selection.json'
        if not selection_path.is_file():
            require_selection(*self.loaded)
        selection, selection_digest = read_bound(selection_path)
        self.selected = require_selection(*self.loaded)
        self.local_frozen = {p:h for p,h in manifest['frozen_files'].items()
                             if resolve(p).is_relative_to(self.run / 'submissions')}
        self.shared = {p:h for p,h in manifest['frozen_files'].items()
                       if not resolve(p).is_relative_to(self.run / 'submissions')}
        merge_bindings(self.shared, manifest['code_hashes'])
        merge_bindings(self.shared, selection['initial_bindings'])
        merge_bindings(self.shared, {rel(manifest_path): manifest_digest, rel(selection_path): selection_digest})
        self.cache = {}
        self.topologies = {}
        self.policy_topology = policy_members(self.run)
        self.policy_view = capture_policy(self.run)
        merge_bindings(self.shared, self.policy_view['bindings'])
        self.verify()

    def validate(self, path):
        path = resolve(path)
        if path.parent.parent.parent != self.run or not any(e['submission_id'] == path.parent.name for e in self.entries):
            raise ValueError('final is not in manifest')
        if path in self.cache:
            record, bindings = self.cache[path]
            verify_binding(bindings)
            if subject_members(path.parent) != self.topologies[path.parent]:
                raise ValueError('review/lifecycle input set changed during validation')
            return deepcopy(record), self.ctx
        folder = path.parent
        topology = subject_members(folder)
        observed = {}
        expected, state, _ = recompute(folder, self.ctx, self.selected, validated_run=self.loaded,
                                       policy_view=self.policy_view, dependency_bindings=observed)
        if expected is None or state not in {'ready', 'final'}:
            raise ValueError('mathematical/quality stages not closed: ' + state)
        stored, final_digest = read_bound(path)
        records.validate_schema(stored, ROOT / '判卷指南/通用/schemas/student_record.schema.json')
        if stored['stage'] != 'final' or stored['questions'] != expected['questions']:
            raise ValueError('final questions do not match reviewed recomputation')
        for key in ('assignment_id', 'run_id', 'submission_id', 'source', 'config_sha256',
                    'rubric_sha256', 'identity', 'reading', 'agent_id'):
            if stored[key] != expected[key]:raise ValueError('final binding differs: ' + key)
        for key in ('score', 'deduction_units', 'review_records'):
            if stored['release'][key] != expected['release'][key]:raise ValueError('final release differs: ' + key)
        if stored['release']['state'] not in {'ready', 'final'}:
            raise ValueError('final release is not ready')
        ledger_path = folder / 'final_dependencies.json'
        ledger, ledger_digest = read_bound(ledger_path)
        if ledger['final_sha256'] != final_digest or ledger['bindings'] != observed:
            raise ValueError('stale final dependency ledger; run finalize')
        personal = {p:h for p,h in self.local_frozen.items() if resolve(p).is_relative_to(folder)}
        merge_bindings(personal, observed)
        merge_bindings(personal, {rel(path): final_digest, rel(ledger_path): ledger_digest,
                                 stored['source']['path']: stored['source']['sha256']})
        verify_binding(personal)
        if subject_members(folder) != topology:
            raise ValueError('review/lifecycle input set changed during validation')
        self.cache[path] = (deepcopy(stored), personal)
        self.topologies[folder] = topology
        return stored, self.ctx

    def verify(self):
        verify_binding(self.shared)
        for _, bindings in self.cache.values():verify_binding(bindings)
        if policy_members(self.run) != self.policy_topology:
            raise ValueError('policy case input set changed during validation')
        for folder, expected in self.topologies.items():
            if subject_members(folder) != expected:
                raise ValueError('review/lifecycle input set changed during validation')

    def expected_bindings(self):
        expected = dict(self.shared)
        for _, bindings in self.cache.values():
            merge_bindings(expected, bindings)
        return expected


def validate_current_final(path, *, session=None):
    path = resolve(path)
    current = session or ValidationSession(path.parent.parent.parent)
    return current.validate(path)


def _feedback_entries(entries, selected_ids):
    available = {e['submission_id'] for e in entries}
    ids = set(selected_ids) if selected_ids is not None else available
    if not ids <= available:
        raise ValueError('unknown selected submission')
    return [entry for entry in entries if entry['submission_id'] in ids]


def probe_feedback(run_path, ids=None, environment=None):
    """Use the selected TeX toolchain to check available, confirmed names."""
    from student_feedback import probe_environment

    run, _, manifest = load_run(run_path)
    entries = _feedback_entries(manifest, ids)
    path = resolve(environment) if environment is not None else run / 'snapshot/environment.json'
    choices, names, omitted = [], [], []
    for entry in entries:
        folder = resolve(entry['output_dir'])
        record_path = next((p for p in (folder / 'final.json', folder / 'initial.json') if p.is_file()), None)
        identity = read(record_path).get('identity', {}) if record_path is not None else {}
        sid = entry['submission_id']
        if identity.get('status') == 'confirmed':
            choices.append(sid)
            names.append(identity['name'])
        else:
            omitted.append(sid)
    profile_bytes = path.read_bytes()
    return {**probe_environment(json.loads(profile_bytes.decode('utf-8-sig')), names),
            'environment': {'path': rel(path), 'sha256': hashlib.sha256(profile_bytes).hexdigest()},
            'checked_submissions': choices, 'unconfirmed_submissions': omitted}


def render_run(run_path, selected_ids=None, *, refresh=False, environment=None):
    run, _, manifest = load_run(run_path)
    entries = _feedback_entries(manifest, selected_ids)
    profile = run / 'snapshot/environment.json'
    expected_environment = None
    if environment is not None and entries:
        from evidence import capture
        captured = capture(run, environment)
        expected_environment = {key: captured[key] for key in ('path', 'sha256')}
        profile = resolve(expected_environment['path'])
    results = []
    for entry in entries:
        sid = entry['submission_id']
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
            result = render_one(final, environment=profile, overrides=overrides)
            layout = read(folder / 'feedback_layout.json')
            if expected_environment is not None and layout.get('render_environment') != expected_environment:
                raise ValueError('rendered environment differs from captured profile')
            result['environment'] = layout.get('render_environment')
            result['warnings'] = [{**warning, 'figure': figure['label']} for figure in layout['figures']
                                  for warning in figure.get('evidence_warnings', [])]
            results.append(result)
        except Exception as exc:
            results.append({'submission_id': sid, 'state': 'output_error', 'error': type(exc).__name__ + ': ' + str(exc)})
    return results


def page_body_text(page):
    """Exclude the standard header/footer bands before matching split prose."""
    rect = page.rect
    return page.get_text('text', clip=pdf.Rect(rect.x0, rect.y0 + 40, rect.x1, rect.y1 - 38))


def visible_math_at_anchor(document, anchor):
    """Check a generated display-math block exists; visual QA still checks meaning."""
    target = document.resolve_names().get(anchor)
    if not target or type(target.get('page')) is not int:
        return False
    page = document[target['page']]
    point = target.get('to')
    if point is None:return False
    # Named destinations use PDF coordinates; text extraction uses the visible
    # page coordinates. Do not treat a bottom-origin destination as a top-origin y.
    point = pdf.Point(*point) * page.transformation_matrix * page.rotation_matrix
    y = point.y
    area = pdf.Rect(0, max(40, y - 2), page.rect.width, min(page.rect.height - 38, y + 145))
    for block in page.get_text('dict', clip=area)['blocks']:
        for line in block.get('lines', []):
            for span in line['spans']:
                value = span.get('text', '')
                center = (span['bbox'][0] + span['bbox'][2]) / 2
                if not page.rect.width * .22 <= center <= page.rect.width * .78:
                    continue
                # Chinese labels and later headings do not stand in for mathematics.
                if not re.search(r'[\u3400-\u9fff]', value) and any(not c.isspace() for c in value):
                    return True
    return False


def inspect_output(folder, *, session=None):
    from student_feedback import INTERNAL, PRESENTATION_VERSION, render_figure, screenshot_options

    folder = resolve(folder)
    plan_path, layout_path, pdf_path = (folder / name for name in ('feedback_plan.json', 'feedback_layout.json', 'feedback.pdf'))
    bound = binding([folder / 'final.json', folder / 'final_dependencies.json'])
    record, ctx = validate_current_final(folder / 'final.json', session=session)
    run = folder.parent.parent
    plan, plan_digest = read_bound(plan_path)
    verify_plan(plan, folder / 'final.json', scope=run / 'run_scope.json')
    layout, layout_digest = read_bound(layout_path)
    pdf_bytes = pdf_path.read_bytes()
    bound.update({rel(plan_path): plan_digest, rel(layout_path): layout_digest,
                  rel(pdf_path): hashlib.sha256(pdf_bytes).hexdigest()})
    visible = {f['finding_id']: f for q in record['questions'] for f in q['findings'] if f['review_state'] == 'confirmed'}
    if {f['finding_id'] for f in layout['findings']} != set(visible) or set(plan['findings']) != set(visible):
        raise ValueError('observation/finding/feedback coverage mismatch')
    issues, warnings, texts, bodies, embedded, viewed = [], [], [], [], set(), []
    environment = layout.get('render_environment')
    environment_path = None
    if environment is not None:
        if not isinstance(environment, dict) or set(environment) != {'path', 'sha256'}:
            issues.append('invalid feedback render environment binding')
        else:
            try:
                environment_path = resolve(environment['path'])
                if rel(environment_path) != environment['path'] or not environment_path.is_file():
                    raise ValueError('environment must reference an existing workspace file')
                if environment_path.parent == run / 'evidence' / 'sha256' and environment_path.stem != environment['sha256']:
                    raise ValueError('captured environment filename must match its SHA-256')
                merge_bindings(bound, binding([environment_path]))
            except (TypeError, ValueError):
                environment_path = None
                issues.append('invalid feedback render environment path')
    elif layout.get('presentation_version') == PRESENTATION_VERSION or plan.get('presentation_version') == PRESENTATION_VERSION:
        issues.append('feedback render environment binding missing')
    with pdf.open(stream=pdf_bytes, filetype='pdf') as doc:
        count = len(doc)
        for item in layout['findings']:
            if (plan['findings'][item['finding_id']].get('correct_math')
                    and layout.get('presentation_version') in {'student-v3', PRESENTATION_VERSION}):
                if not item.get('math_anchor') or not visible_math_at_anchor(doc, item['math_anchor']):
                    issues.append('displayed correction formula missing: ' + item['finding_id'])
        for n, page in enumerate(doc, 1):
            texts.append(page.get_text())
            bodies.append(page_body_text(page))
            ip = folder / 'feedback_preview' / f'page-{n:04}.png'
            preview_bytes = ip.read_bytes()
            preview_digest = hashlib.sha256(preview_bytes).hexdigest()
            zoom = 1800 / max(page.rect.width, page.rect.height)
            pix = page.get_pixmap(matrix=pdf.Matrix(zoom, zoom), alpha=False)
            with Image.open(io.BytesIO(preview_bytes)) as image:
                if image.convert('RGB').tobytes() != pix.samples:
                    issues.append('preview does not match PDF page ' + str(n))
            merge_bindings(bound, {rel(ip): preview_digest})
            viewed.append({'page': n, 'path': rel(ip), 'sha256': preview_digest})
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
    body = ''.join(bodies)
    compact = ''.join(text.split())
    cjk = lambda s: ''.join(re.findall(r'[\u4e00-\u9fff]', s))
    if record['identity']['name'] not in text or record['identity']['student_id'] not in text or record['release']['score'] not in text:
        issues.append('identity/score missing in PDF')
    if DRAFT.search(text) or INTERNAL.search(text):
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
            if len(expected) >= 5 and expected not in cjk(body):
                issues.append('feedback body missing: ' + item['finding_id'] + '.' + field)
        if finding['applied_units'] == 0 and '不扣分' not in item['heading']:
            issues.append('zero-unit error not labeled')
    regions = {r['region_id']: r for r in record['reading']['regions']}
    for figure in layout['figures']:
        ip = folder / figure['name']
        crop_bytes = ip.read_bytes()
        crop_digest = hashlib.sha256(crop_bytes).hexdigest()
        source_page = resolve(figure['source_page'])
        page_digest = sha(source_page)
        if crop_digest != figure['image_sha256'] or page_digest != figure['source_page_sha256']:
            issues.append('source/crop image changed')
        with Image.open(io.BytesIO(crop_bytes)) as image:
            crop_size, crop_pixels = image.size, image.convert('RGB').tobytes()
        if hashlib.sha256(crop_pixels).hexdigest() not in embedded:
            issues.append('declared evidence not embedded in PDF')
        if figure['label'] not in compact:
            issues.append('figure reference missing')
        merge_bindings(bound, {rel(ip): crop_digest, rel(source_page): page_digest})
        if 'render_options' in figure:
            rid = figure['region_id']
            if rid not in regions:
                issues.append('figure references unknown region')
                continue
            options = screenshot_options(plan, rid)
            if figure['render_options'] != options:
                issues.append('figure settings differ from bound display plan')
            if figure.get('source_pdf'):
                merge_bindings(bound, binding([resolve(figure['source_pdf'])]))
            expected_image, expected_info = render_figure(record, folder / 'final.json', regions[rid], options)
            warnings.extend({**warning, 'figure': figure['label']}
                            for warning in expected_info.pop('evidence_warnings', ()))
            if any(figure.get(key) != value for key, value in expected_info.items()):
                issues.append('figure source geometry differs from rendering')
            if crop_size != expected_image.size or crop_pixels != expected_image.tobytes():
                issues.append('figure differs from source region rendering')
    log = folder / 'feedback.log'
    if log.exists():
        log_bytes = log.read_bytes()
        merge_bindings(bound, {rel(log): hashlib.sha256(log_bytes).hexdigest()})
        if 'Missing character:' in log_bytes.decode('utf-8', errors='replace'):
            issues.append('font has missing characters')
    if environment_path is not None and bound[rel(environment_path)] != environment['sha256']:
        issues.append('feedback render environment changed')
    verify_binding(bound)
    return {'submission_id': record['submission_id'], 'phase': ctx.phase, 'page_count': count,
            'score': record['release']['score'], 'issues': issues, 'warnings': warnings, 'bindings': bound,
            'preview_pages': viewed, 'all_pages_actually_viewed': False, 'scope': 'mechanical checks only'}


def accept_qa(folder, reviewer, attest, visual_issues=None):
    if not attest or not reviewer.strip():
        raise ValueError('actual full-page viewing and a named reviewer are required')
    result = inspect_output(folder)
    result['issues'] += visual_issues or []
    result.update(reviewed_by=reviewer, reviewed_at=now(), all_pages_actually_viewed=True,
                  scope='named reviewer attests actual receipt/inspection of every current preview page',
                  status='passed' if not result['issues'] else 'failed')
    verify_binding(result['bindings'])
    archive(resolve(folder) / 'qa.json')
    write_json(resolve(folder) / 'qa.json', result)
    return result


def release(run_path, selected_ids=None, *, write=False, transaction=None, progress=None):
    session = ValidationSession(run_path)
    run, ctx, entries = session.loaded
    ids = set(selected_ids) if selected_ids else {e['submission_id'] for e in entries}
    if not ids <= {e['submission_id'] for e in entries}:
        raise ValueError('unknown publication selection')
    chosen, expected, names, warnings = [], {}, set(), []
    total = len(ids)
    completed = 0
    for entry in entries:
        if entry['submission_id'] not in ids:
            continue
        folder = resolve(entry['output_dir'])
        completed += 1
        update = {'stage': 'preflight', 'current': completed, 'total': total, 'submission_id': entry['submission_id']}
        if progress is not None:progress(update)
        else:print(json.dumps(update, ensure_ascii=False), file=sys.stderr, flush=True)
        record, _ = validate_current_final(folder / 'final.json', session=session)
        qa_path = folder / 'qa.json'
        qa, qa_digest = read_bound(qa_path)
        current = inspect_output(folder, session=session)
        if qa.get('status') != 'passed' or qa.get('all_pages_actually_viewed') is not True or qa.get('issues') or current['issues'] or qa['bindings'] != current['bindings']:
            raise ValueError('current passing visual QA required: ' + entry['submission_id'])
        if current.get('warnings'):
            warnings.append({'submission_id': entry['submission_id'], 'warnings': current['warnings']})
        safe_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', record['identity']['student_id'] + '_' + record['identity']['name'])[:100]
        name = safe_name + '_' + entry['submission_id'] + '_反馈.pdf'
        if name.casefold() in names:
            raise ValueError('duplicate delivery filename')
        names.add(name.casefold())
        pdf_path = rel(folder / 'feedback.pdf')
        pdf_digest = qa['bindings'][pdf_path] if pdf_path in qa['bindings'] else sha(folder / 'feedback.pdf')
        merge_bindings(expected, qa['bindings'])
        merge_bindings(expected, {rel(qa_path): qa_digest, pdf_path: pdf_digest})
        chosen.append({'submission_id': entry['submission_id'], 'name': record['identity']['name'],
                       'student_id': record['identity']['student_id'], 'score': record['release']['score'],
                       'source_pdf': pdf_path, 'filename': name, 'sha256': pdf_digest})
    if not chosen:
        raise ValueError('nothing selected')
    session.verify()
    merge_bindings(expected, session.expected_bindings())
    verify_binding(expected)
    if not write:
        return {'write': False, 'eligible': len(chosen), 'phase': ctx.phase, 'scope': 'local delivery only',
                'warnings': warnings}
    tx = safe_id(transaction) if transaction else 'release-' + uuid.uuid4().hex[:16]
    parent = ROOT / 'output' / ctx.assignment['assignment_id'] / run.name / ('calibration' if ctx.phase == 'calibration' else 'production')
    staging, committed = parent / ('.staging-' + tx), parent / tx
    planned = {'transaction': tx, 'run': rel(run), 'phase': ctx.phase, 'bindings': expected, 'students': chosen}
    if committed.exists():
        manifest = read(committed / 'release.json')
        if manifest['plan'] != planned:
            raise ValueError('transaction exists for different inputs')
        verify_binding(manifest['files'])
    else:
        staging.mkdir(parents=True, exist_ok=True)
        write_json(staging / 'transaction.json', planned, immutable=True)
        session.verify()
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
        session.verify()
        os.replace(staging, committed)
    verify_binding(planned['bindings'])
    session.verify()
    write_json(parent / 'current.json', {'transaction': tx, 'directory': rel(committed),
               'release_sha256': sha(committed / 'release.json'), 'phase': ctx.phase})
    return {'write': True, 'transaction': tx, 'students': len(chosen), 'directory': rel(committed),
            'warnings': warnings, 'resume': 'repeat with the same --transaction if interrupted', 'external_messages_sent': 0}
