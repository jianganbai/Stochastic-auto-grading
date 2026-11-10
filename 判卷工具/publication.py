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
from feedback import build_plan, verify_plan
from output_tools import render_one
from runfiles import load_run, recompute, review_paths, require_selection
from common import ROOT, read, sha, rel, resolve, verify_binding, binding, write_json, write_bytes, archive, now, safe_id


class ValidationSession:
    """A single-call validation context; never retained across operations.

    Shared rules and the deterministic sample are validated once. Student-local
    evidence remains independently checked, and all captured bytes are checked
    again before a release can commit or update its current pointer.
    """
    def __init__(self, run_path):
        self.loaded = load_run(run_path)
        self.run, self.ctx, self.entries = self.loaded
        self.selected = require_selection(*self.loaded)
        manifest = read(self.run / 'snapshot_manifest.json')
        self.local_frozen = {p:h for p,h in manifest['frozen_files'].items()
                             if resolve(p).is_relative_to(self.run / 'submissions')}
        self.shared = {p:h for p,h in manifest['frozen_files'].items()
                       if not resolve(p).is_relative_to(self.run / 'submissions')}
        self.shared.update(manifest['code_hashes'])
        self.shared.update(read(self.run / 'clean_review_selection.json')['initial_bindings'])
        self.shared.update(binding([self.run / 'snapshot_manifest.json', self.run / 'clean_review_selection.json']))
        self.cache = {}
        self.topologies = {}
        self.policy_topology = self._policy_topology()
        self.shared.update(binding([self.run / p for p in self.policy_topology]))

    def _policy_topology(self):
        return tuple(sorted(p.relative_to(self.run).as_posix()
                            for p in (self.run / 'policy_cases').rglob('*.json')))

    @staticmethod
    def _topology(folder):
        patterns = ('reviews/*.review.json', 'reviews/*.supplemental.json',
                    'lifecycle/**/*.json',
                    'teacher_rulings*.json')
        return tuple(sorted({p.relative_to(folder).as_posix() for pattern in patterns for p in folder.glob(pattern)}))

    def validate(self, path):
        path = resolve(path)
        if path.parent.parent.parent != self.run or not any(e['submission_id'] == path.parent.name for e in self.entries):
            raise ValueError('final is not in manifest')
        if path in self.cache:
            record, bindings = self.cache[path]
            verify_binding(bindings)
            return deepcopy(record), self.ctx
        folder = path.parent
        topology = self._topology(folder)
        expected, state, dependencies = recompute(folder, self.ctx, self.selected, validated_run=self.loaded)
        if expected is None or state not in {'ready', 'final'}:
            raise ValueError('mathematical/quality stages not closed: ' + state)
        stored = read(path)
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
        ledger = read(ledger_path)
        verify_binding(ledger['bindings'])
        if ledger['final_sha256'] != sha(path) or set(ledger['bindings']) != {rel(p) for p in dependencies}:
            raise ValueError('stale final dependency ledger; run finalize')
        personal = {p:h for p,h in self.local_frozen.items() if resolve(p).is_relative_to(folder)}
        personal.update(ledger['bindings'])
        personal.update(binding([path, ledger_path]))
        personal[rel(resolve(stored['source']['path']))] = stored['source']['sha256']
        verify_binding(personal)
        self.cache[path] = (deepcopy(stored), personal)
        if self._topology(folder) != topology:
            raise ValueError('review/lifecycle input set changed during validation')
        self.topologies[folder] = topology
        return stored, self.ctx

    def verify(self):
        verify_binding(self.shared)
        for _, bindings in self.cache.values():verify_binding(bindings)
        if self._policy_topology() != self.policy_topology:
            raise ValueError('policy case input set changed during validation')
        for folder, expected in self.topologies.items():
            if self._topology(folder) != expected:
                raise ValueError('review/lifecycle input set changed during validation')

    def dependencies(self):
        paths = set(self.shared)
        for _, bindings in self.cache.values():paths.update(bindings)
        return [resolve(p) for p in sorted(paths)]


def validate_current_final(path, *, session=None):
    path = resolve(path)
    current = session or ValidationSession(path.parent.parent.parent)
    return current.validate(path)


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
    folder = resolve(folder)
    record, ctx = validate_current_final(folder / 'final.json', session=session)
    run = folder.parent.parent
    plan = read(folder / 'feedback_plan.json')
    verify_plan(plan, folder / 'final.json', scope=run / 'run_scope.json')
    layout = read(folder / 'feedback_layout.json')
    visible = {f['finding_id']: f for q in record['questions'] for f in q['findings'] if f['review_state'] == 'confirmed'}
    if {f['finding_id'] for f in layout['findings']} != set(visible) or set(plan['findings']) != set(visible):
        raise ValueError('observation/finding/feedback coverage mismatch')
    dependencies = [folder / leaf for leaf in ('final.json', 'final_dependencies.json', 'feedback_plan.json',
                    'feedback_layout.json', 'feedback.pdf')]
    issues, texts, bodies, embedded, viewed = [], [], [], set(), []
    with pdf.open(folder / 'feedback.pdf') as doc:
        count = len(doc)
        for item in layout['findings']:
            if plan['findings'][item['finding_id']].get('correct_math') and layout.get('presentation_version') == 'student-v3':
                if not item.get('math_anchor') or not visible_math_at_anchor(doc, item['math_anchor']):
                    issues.append('displayed correction formula missing: ' + item['finding_id'])
        for n, page in enumerate(doc, 1):
            texts.append(page.get_text())
            bodies.append(page_body_text(page))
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
    body = ''.join(bodies)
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
            if len(expected) >= 5 and expected not in cjk(body):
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
        if 'render_options' in figure:
            from student_feedback import render_figure, screenshot_options
            regions = {r['region_id']: r for r in record['reading']['regions']}
            rid = figure['region_id']
            if rid not in regions:
                issues.append('figure references unknown region')
                continue
            options = screenshot_options(plan, rid)
            if figure['render_options'] != options:
                issues.append('figure settings differ from bound display plan')
            expected_image, expected_info = render_figure(record, folder / 'final.json', regions[rid], options)
            if any(figure.get(key) != value for key, value in expected_info.items()):
                issues.append('figure source geometry differs from rendering')
            with Image.open(ip) as image:
                if image.size != expected_image.size or image.convert('RGB').tobytes() != expected_image.tobytes():
                    issues.append('figure differs from source region rendering')
            if figure.get('source_pdf'):
                dependencies.append(resolve(figure['source_pdf']))
    log = folder / 'feedback.log'
    if log.exists():
        dependencies.append(log)
        if 'Missing character:' in log.read_text(encoding='utf-8', errors='replace'):
            issues.append('font has missing characters')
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


def release(run_path, selected_ids=None, *, write=False, transaction=None, progress=None):
    session = ValidationSession(run_path)
    run, ctx, entries = session.loaded
    ids = set(selected_ids) if selected_ids else {e['submission_id'] for e in entries}
    if not ids <= {e['submission_id'] for e in entries}:
        raise ValueError('unknown publication selection')
    chosen, deps, names = [], [run / 'clean_review_selection.json', run / 'snapshot_manifest.json'], set()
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
        qa = read(folder / 'qa.json')
        verify_binding(qa['bindings'])
        current = inspect_output(folder, session=session)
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
    session.verify()
    deps += session.dependencies()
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
            'resume': 'repeat with the same --transaction if interrupted', 'external_messages_sent': 0}
