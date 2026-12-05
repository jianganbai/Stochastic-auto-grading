"""Generic preparation, immutable stage acceptance and read-only recomputation."""
from pathlib import Path
import hashlib
import json
import math
import os

import pymupdf as pdf
import records
import quality
from common import ROOT, read, sha, rel, resolve, write_json, write_bytes, binding, verify_binding, now, safe_id
from text_integrity import validate_new_text


READING_CROPS_VERSION = 1
LONG_PAGE_ASPECT_RATIO = 3
READING_CROP_SHORT_EDGE_PX = 1650
READING_CROP_LONG_EDGE_PX = 2600
MAX_READING_CROPS_PER_PAGE = 32


def load_run(path):
    run = resolve(path)
    manifest = read(run / 'snapshot_manifest.json')
    # Keep shared rules fatal, but validate student-local files inside that job.
    # Their hashes remain mandatory; a damaged job must not hide other statuses.
    verify_binding({p: h for p, h in manifest['frozen_files'].items()
                    if not resolve(p).is_relative_to(run / 'submissions')})
    verify_binding(manifest['code_hashes'])
    ctx = records.load_config(run / 'snapshot/assignment.json', scope=run / 'run_scope.json', agent_id='controller')
    entries = [json.loads(line) for line in (run / 'manifest.jsonl').read_text(encoding='utf-8').splitlines() if line.strip()]
    if len({e['submission_id'] for e in entries}) != len(entries):
        raise ValueError('duplicate manifest submission')
    for entry in entries:
        sid = safe_id(entry['submission_id'])
        if entry['output_dir'] != rel(run / 'submissions' / sid):
            raise ValueError('manifest output directory mismatch')
    allowed = set(ctx.scope['selection']['files'])
    if {e['source_path'] for e in entries} != allowed:
        raise ValueError('manifest/scope mismatch')
    return run, ctx, entries


def load_job(path, *, validated_run=None):
    path = resolve(path)
    run = path.parent.parent.parent
    if validated_run is None:
        _, ctx, entries = load_run(run)
    else:
        checked_run, ctx, entries = validated_run
        if resolve(checked_run) != run:
            raise ValueError('validated run does not match this job')
    frozen = read(run / 'snapshot_manifest.json')['frozen_files']
    local = {p: h for p, h in frozen.items() if resolve(p).is_relative_to(path.parent)}
    if not {rel(path), rel(path.parent / 'source.json')} <= set(local):
        raise ValueError('job/source absent from frozen manifest')
    verify_binding(local)
    job = read(path)
    if path.parent.name != job['submission_id'] or rel(path.parent) != job['output_dir']:
        raise ValueError('job/output mismatch')
    if not any(e['submission_id'] == job['submission_id'] for e in entries):
        raise ValueError('unknown job')
    if job['assignment_id'] != ctx.assignment['assignment_id'] or job['run_id'] != run.name:
        raise ValueError('job run/assignment mismatch')
    if sha(resolve(job['source']['path'])) != job['source']['sha256']:
        raise ValueError('source PDF changed; create a new input version/run')
    return job, run, ctx


def _reading_crop_path(folder, page_no, part_no):
    return folder / 'crops' / 'reading' / f'page-{page_no:04d}-part-{part_no:02d}.png'


def _render_reading_crops(folder, page, page_no, overview_zoom):
    """Render overlapping strips in the rotated visible page coordinate system."""
    rect = page.rect
    vertical = rect.height >= rect.width
    long_side = max(rect.width, rect.height)
    short_side = min(rect.width, rect.height)
    if short_side <= 0 or long_side < short_side * LONG_PAGE_ASPECT_RATIO:
        return []

    # Widen each strip's coverage on extreme pages so a bounded number can
    # still cover the full page. Distribute start positions evenly.
    advance_fraction = 5 / 6
    span = max(4 * short_side / (3 * long_side),
               1 / (1 + (MAX_READING_CROPS_PER_PAGE - 1) * advance_fraction))
    count = min(MAX_READING_CROPS_PER_PAGE, 1 + math.ceil((1 - span) / (span * advance_fraction)))
    step = (1 - span) / (count - 1)
    zoom = max(overview_zoom, min(READING_CROP_SHORT_EDGE_PX / short_side,
                                  READING_CROP_LONG_EDGE_PX / (span * long_side)))
    matrix = pdf.Matrix(zoom, zoom)
    crops = []
    for index in range(count):
        start = index * step
        end = 1 if index == count - 1 else start + span
        bbox = [0, start, 1, end] if vertical else [start, 0, end, 1]
        clip = pdf.Rect(rect.x0 + bbox[0] * rect.width, rect.y0 + bbox[1] * rect.height,
                        rect.x0 + bbox[2] * rect.width, rect.y0 + bbox[3] * rect.height)
        pix = page.get_pixmap(matrix=matrix, clip=clip, alpha=False, annots=True)
        path = _reading_crop_path(folder, page_no, index + 1)
        if path.resolve() != path:
            raise ValueError('reading crop path must be inside the submission crop directory')
        write_bytes(path, pix.tobytes('png'))
        crops.append({'page_no': page_no, 'part_no': index + 1, 'bbox_norm': bbox,
                      'image_path': rel(path), 'image_sha256': sha(path),
                      'width': pix.width, 'height': pix.height,
                      'render_matrix': list(matrix), 'pixmap_origin': [pix.x, pix.y]})
    return crops


def load_prepared(folder, page_count):
    """Check the prepared manifest and restrict role evidence to rendered source paths."""
    prepared = read(folder / 'pages/prepared.json')
    files = prepared['files']
    pages = [folder / 'pages' / f'page-{n:04d}.png' for n in range(1, page_count + 1)]
    canonical = [p.with_suffix(suffix) for p in pages for suffix in ('.png', '.txt', '.json')]
    if any(p.resolve() != p for p in canonical):
        raise ValueError('source page manifest includes non-source or noncanonical files')
    if any(rel(p) not in files for p in pages):
        raise ValueError('canonical source page manifest is incomplete')

    allowed = {rel(p) for p in canonical}
    crops = prepared.get('source_crops', [])
    if not isinstance(crops, list):
        raise ValueError('invalid source crop manifest')
    previous_page, previous_part = 0, 0
    for crop in crops:
        if not isinstance(crop, dict) or set(crop) != {
                'page_no', 'part_no', 'bbox_norm', 'image_path', 'image_sha256',
                'width', 'height', 'render_matrix', 'pixmap_origin'}:
            raise ValueError('invalid source crop manifest entry')
        page_no, part_no = crop['page_no'], crop['part_no']
        if (type(page_no) is not int or not 1 <= page_no <= page_count or page_no < previous_page
                or type(part_no) is not int or not 1 <= part_no <= MAX_READING_CROPS_PER_PAGE
                or part_no != (previous_part + 1 if page_no == previous_page else 1)):
            raise ValueError('invalid source crop page or part order')
        path = _reading_crop_path(folder, page_no, part_no)
        if path.resolve() != path or crop['image_path'] != rel(path):
            raise ValueError('source page manifest includes non-source or noncanonical files')
        image_path = crop['image_path']
        if image_path not in files or files[image_path] != crop['image_sha256']:
            raise ValueError('source crop must match its prepared file binding')
        bbox, matrix, origin = crop['bbox_norm'], crop['render_matrix'], crop['pixmap_origin']
        if (not isinstance(bbox, list) or len(bbox) != 4
                or not all(type(coord) in (int, float) for coord in bbox)
                or not (0 <= bbox[0] < bbox[2] <= 1 and 0 <= bbox[1] < bbox[3] <= 1)
                or not isinstance(matrix, list) or len(matrix) != 6
                or not all(type(value) in (int, float) and math.isfinite(value) for value in matrix)
                or not isinstance(origin, list) or len(origin) != 2
                or not all(type(coord) is int for coord in origin)
                or not all(type(crop[dim]) is int and crop[dim] > 0 for dim in ('width', 'height'))):
            raise ValueError('invalid source crop geometry')
        allowed.add(image_path)
        previous_page, previous_part = page_no, part_no
    if not set(files) <= allowed:
        raise ValueError('source page manifest includes non-source or noncanonical files')
    verify_binding(files)
    return prepared, pages, crops


def prepare(job_path):
    job, run, ctx = load_job(job_path)
    if not ctx.scope['allow_grading']:
        raise ValueError('scope does not allow student preparation for grading')
    if job.get('technical_error'):
        raise ValueError(job['technical_error'])
    folder = resolve(job['output_dir'])
    pages = folder / 'pages'
    meta = read(run / 'snapshot/metadata.json')
    edge = meta['render_long_edge_px']
    if type(edge) is not int or not 1000 <= edge <= 10000:
        raise ValueError('render_long_edge_px outside supported range')
    params = {'source_sha256': job['source']['sha256'], 'renderer': 'pymupdf ' + pdf.VersionBind,
              'long_edge_px': edge, 'annots': True, 'page_count': job['page_count'],
              'reading_crops_version': READING_CROPS_VERSION}
    done = pages / 'prepared.json'
    if done.exists():
        old = read(done)
        if old['parameters'] == params:
            load_prepared(folder, job['page_count'])
            return {'submission_id': job['submission_id'], 'state': 'prepared', 'cache': 'verified'}
    if (folder / 'initial.json').exists() or any((folder / 'reviews').glob('*.notes.receipt.json')):
        raise ValueError(
            'render parameters or manifest changed after judgment or sealed notes; preserve old evidence and start a new run')
    pages.mkdir(exist_ok=True)
    files = []
    crops = []
    with pdf.open(resolve(job['source']['path'])) as doc:
        if doc.needs_pass or len(doc) != job['page_count']:
            raise ValueError('PDF page count/password changed')
        for n, page in enumerate(doc, 1):
            target = pages / f'page-{n:04}.png'
            zoom = edge / max(page.rect.width, page.rect.height)
            pix = page.get_pixmap(matrix=pdf.Matrix(zoom, zoom), alpha=False, annots=True)
            write_bytes(target, pix.tobytes('png'))
            write_bytes(target.with_suffix('.txt'), page.get_text('text').encode('utf-8'))
            write_json(target.with_suffix('.json'), {'page_no': n, 'source_sha256': params['source_sha256'],
                       'image_path': rel(target), 'image_sha256': sha(target), 'width': pix.width, 'height': pix.height,
                       'page_rect': list(page.rect), 'cropbox': list(page.cropbox), 'mediabox': list(page.mediabox),
                       'rotation': page.rotation, 'render_matrix': list(pdf.Matrix(zoom, zoom)),
                       'rotation_matrix': list(page.rotation_matrix), 'derotation_matrix': list(page.derotation_matrix),
                       'renderer': params['renderer'], 'annots': True})
            files += [target, target.with_suffix('.txt'), target.with_suffix('.json')]
            crops.extend(_render_reading_crops(folder, page, n, zoom))
    files += [resolve(crop['image_path']) for crop in crops]
    write_json(done, {'parameters': params, 'files': binding(files), 'source_crops': crops})
    return {'submission_id': job['submission_id'], 'state': 'prepared', 'pages': job['page_count'], 'cache': 'rendered, not yet viewed'}


def commit_path(subject):
    return subject.with_name(subject.stem + '.commit.json')


def audit_path(subject):
    return subject.with_name(subject.stem + '.audit.json')


def intent_path(subject):
    return subject.with_name(subject.stem + '.intent.json')


def verify_commit(subject):
    receipt = read(commit_path(subject))
    verify_binding(receipt['bindings'])
    expected = {rel(subject), rel(audit_path(subject))}
    if set(receipt['bindings']) != expected:
        raise ValueError('stage commit does not bind subject and audit')


def review_paths(folder):
    import lifecycle
    return lifecycle.active_review_paths(folder)


def all_review_paths(folder):
    """Historical stage files remain present even when explicitly invalidated."""
    return sorted((Path(folder) / 'reviews').glob('*.review.json'))


def review_context(path, folder):
    audit = read(audit_path(path))
    considered = audit.get('considered_reviews', {})
    verify_binding(considered)
    others = []
    for p in considered:
        rp = resolve(p)
        if rp.parent != folder / 'reviews' or rp == path or not rp.name.endswith('.review.json'):
            raise ValueError('invalid considered review path')
        others.append(read(rp))
    return audit, others


def validate_images(folder, images, page_count=None):
    if not images:
        raise ValueError('actual viewed image declarations are required')
    paths = {resolve(p) for p in images}
    for p in paths:
        if not p.is_relative_to(folder) or p.suffix.lower() not in {'.png', '.jpg', '.jpeg', '.webp'} or not p.is_file():
            raise ValueError('viewed evidence must be this submission\'s saved image file')
    if page_count is not None:
        canonical = {folder / 'pages' / f'page-{n:04}.png' for n in range(1, page_count + 1)}
        if not canonical <= paths:
            raise ValueError('whole-submission reading must declare every canonical page image')


def accept_initial(job_path, record_path, audit_draft):
    job, run, ctx = load_job(job_path)
    folder, source = resolve(job['output_dir']), resolve(record_path)
    source_bytes = source.read_bytes()
    validate_new_text(json.loads(source_bytes.decode('utf-8-sig')), label='initial')
    record = records.validate_record(source, ctx)
    if record['stage'] != 'initial' or record['submission_id'] != job['submission_id'] or record['run_id'] != job['run_id']:
        raise ValueError('initial identity/run mismatch')
    if record['source'] != job['source'] or record['reading']['page_count'] != job['page_count']:
        raise ValueError('initial source/page count mismatch')
    load_prepared(folder, job['page_count'])
    validate_images(folder, record['reading']['images_viewed'], job['page_count'])
    draft = read(resolve(audit_draft))
    validate_new_text(draft, label='initial_audit')
    audit = quality.bind_audit(draft, source, source, run / 'snapshot/grading_spec.json', kind='initial')
    quality.validate_audit(audit, source, source, run / 'snapshot/grading_spec.json', ctx.assignment)
    target = folder / 'initial.json'
    if hashlib.sha256(source_bytes).hexdigest() != audit['subject_sha256']:
        raise ValueError('initial draft changed during acceptance')
    write_bytes(target, source_bytes, immutable=True)
    write_json(audit_path(target), audit, immutable=True)
    if not commit_path(target).exists():
        write_json(commit_path(target), {'accepted_at': now(), 'bindings': binding([target, audit_path(target)])}, immutable=True)
    else:
        verify_commit(target)
    return {'submission_id': job['submission_id'], 'stage': 'initial', 'state': 'accepted'}


def seal_notes(job_path, review_id, notes_path):
    job, run, _ = load_job(job_path)
    review_id = safe_id(review_id)
    folder = resolve(job['output_dir'])
    notes_bytes = resolve(notes_path).read_bytes()
    notes = json.loads(notes_bytes.decode('utf-8-sig'))
    validate_new_text(notes, label='blind_notes')
    quality.text(notes.get('author_id'), 'notes author')
    if notes.get('prior_exposure') is not False:
        raise ValueError('notes already exposed/unknown: disclose and assign another unexposed reviewer')
    if notes.get('source_sha256') != job['source']['sha256']:
        raise ValueError('notes source binding mismatch')
    if not notes.get('images_viewed') or not isinstance(notes.get('issues'), list):
        raise ValueError('notes require actual images_viewed and an explicit issues list')
    all_requirements = read(run / 'snapshot/grading_spec.json')['requirements']
    all_qids = {r['question_id'] for r in all_requirements}
    selected_qids = set(notes.get('questions_reviewed') or all_qids)
    if not selected_qids <= all_qids:
        raise ValueError('independent notes refer to unknown questions')
    reqs = {r['requirement_id'] for r in all_requirements if r['question_id'] in selected_qids}
    checks = notes.get('requirement_checks', [])
    if len(checks) != len(reqs) or {c.get('requirement_id') for c in checks} != reqs:
        raise ValueError('independent notes must cover every completion requirement before initial exposure')
    ids = [i.get('issue_id') for i in notes['issues']]
    if len(set(ids)) != len(ids) or any(not i for i in ids):
        raise ValueError('unique independent note issue IDs required')
    if any(i.get('requirement_id') not in reqs for i in notes['issues']):
        raise ValueError('independent note issue outside sealed requirements')
    for check in checks:
        if check.get('logic') not in {'valid', 'invalid', 'uncertain'} or check.get('completion') not in {'complete', 'incomplete', 'uncertain'}:
            raise ValueError('independent completion/logic checks required')
        quality.text(check.get('reason'), 'independent evidence/reason')
        if check['logic'] != 'valid' or check['completion'] != 'complete':
            if not any(i.get('requirement_id') == check['requirement_id'] for i in notes['issues']):
                raise ValueError('independent notes silently drop an observed problem')
    validate_images(folder, notes['images_viewed'], job['page_count'] if selected_qids == all_qids else None)
    target = folder / 'reviews' / (review_id + '.notes.json')
    receipt = folder / 'reviews' / (review_id + '.notes.receipt.json')
    write_bytes(target, notes_bytes, immutable=True)
    value = {'sealed_at': now(), 'author_id': notes['author_id'], 'notes_path': rel(target),
             'protocol': 'notes saved before exposing initial; actual exposure order also depends on tool/agent conduct',
             'bindings': binding([target, run / 'snapshot/grading_spec.json'] + [resolve(p) for p in notes['images_viewed']])}
    if not receipt.exists():
        write_json(receipt, value, immutable=True)
    else:
        verify_binding(read(receipt)['bindings'])
    return {'receipt': rel(receipt), 'state': 'notes sealed; initial may now be opened'}


def accept_review(job_path, record_path, audit_draft, notes_receipt):
    job, run, ctx = load_job(job_path)
    folder, source, receipt = resolve(job['output_dir']), resolve(record_path), resolve(notes_receipt)
    initial = folder / 'initial.json'
    verify_commit(initial)
    source_bytes = source.read_bytes()
    review = json.loads(source_bytes.decode('utf-8-sig'))
    validate_new_text(review, label='review')
    rid = safe_id(review['review_id'])
    target = folder / 'reviews' / (rid + '.review.json')
    if target.exists() and sha(target) != sha(source):
        raise ValueError('review retry must use the exact original subject bytes')
    if receipt != folder / 'reviews' / (rid + '.notes.receipt.json'):
        raise ValueError('notes receipt/review ID mismatch')
    receipt_data = read(receipt)
    if 'supplemental' in receipt_data:
        declaration = folder / 'reviews' / (rid + '.supplemental.json')
        if not declaration.exists() or read(declaration) != receipt_data['supplemental']:
            raise ValueError('supplemental exposure declaration missing or mismatched')
    others = [p for p in review_paths(folder) if p != target]
    records.validate_review(source, initial, ctx, other_reviews=others)
    validate_images(folder, review['images_viewed'], job['page_count'] if set(review['questions_reviewed']) == set(ctx.assignment['question_ids']) else None)
    draft = read(resolve(audit_draft))
    validate_new_text(draft, label='review_audit')
    intent = intent_path(target)
    if intent.exists():
        saved = read(intent)
        if saved['subject_sha256'] != sha(source):
            raise ValueError('review retry must use the exact original subject bytes')
        draft['considered_reviews'] = saved['audit'].get('considered_reviews', {})
    elif audit_path(target).exists():
        # Completed legacy stages have an audit but no intent sidecar.
        draft['considered_reviews'] = read(audit_path(target)).get('considered_reviews', {})
    elif target.exists():
        raise ValueError('legacy partial review lacks audit/intent; preserve it and recover the original audit before retry')
    else:
        draft['considered_reviews'] = binding(others)
    verify_binding(draft['considered_reviews'])
    known = [read(resolve(p)) for p in draft['considered_reviews']]
    audit = quality.bind_audit(draft, source, initial, run / 'snapshot/grading_spec.json', kind='review', receipt=receipt)
    quality.validate_audit(audit, source, initial, run / 'snapshot/grading_spec.json', ctx.assignment,
                           all_reviews=known + [review], receipt_path=receipt)
    if audit_path(target).exists() and read(audit_path(target)) != audit:
        raise ValueError('review retry must use the original audit')
    if hashlib.sha256(source_bytes).hexdigest() != audit['subject_sha256']:
        raise ValueError('review draft changed during acceptance')
    # Persist the exact validated retry inputs before installing any stage file.
    write_json(intent, {'subject_sha256': audit['subject_sha256'], 'audit': audit}, immutable=True)
    write_bytes(target, source_bytes, immutable=True)
    write_json(audit_path(target), audit, immutable=True)
    if not commit_path(target).exists():
        write_json(commit_path(target), {'accepted_at': now(), 'bindings': binding([target, audit_path(target)])}, immutable=True)
    else:
        verify_commit(target)
    return {'submission_id': job['submission_id'], 'stage': 'review', 'state': 'accepted', 'path': rel(target)}


def accept_supplemental_review(job_path, record_path, audit_draft, notes_receipt, *, prior_exposure):
    """Reuse specific old observations; this is expressly not another blind read."""
    if prior_exposure is not True:
        raise ValueError('supplemental review must disclose subsequent initial exposure')
    job, run, _ = load_job(job_path)
    folder, source, original = resolve(job['output_dir']), resolve(record_path), resolve(notes_receipt)
    review = read(source)
    validate_new_text(review, label='supplemental_review')
    draft = read(resolve(audit_draft))
    validate_new_text(draft, label='supplemental_audit')
    rid = safe_id(review['review_id'])
    if original.parent != folder / 'reviews' or not original.name.endswith('.notes.receipt.json'):
        raise ValueError('supplemental notes receipt must belong to this submission')
    saved = read(original)
    verify_binding(saved['bindings'])
    if 'supplemental' in saved:
        raise ValueError('supplemental reuse must point directly to original sealed observations')
    if saved['author_id'] != review['reviewer_agent_id']:
        raise ValueError('supplemental author must be the original independent observer')
    original_review = original.with_name(original.name.removesuffix('.notes.receipt.json') + '.review.json')
    if original_review.exists() and original_review not in review_paths(folder):
        raise ValueError('invalidated observations cannot support a supplemental review')
    receipt = folder / 'reviews' / (rid + '.notes.receipt.json')
    if receipt == original:
        raise ValueError('supplemental review requires a distinct review ID')
    declaration = {'original_receipt_path': rel(original), 'original_receipt_sha256': sha(original),
                   'prior_exposure': True}
    value = {'author_id': saved['author_id'], 'notes_path': saved['notes_path'],
             'protocol': 'supplemental reuse of prior observations; not a new blind review',
             'supplemental': declaration, 'bindings': {**saved['bindings'], rel(original): sha(original)}}
    target = folder / 'reviews' / (rid + '.review.json')
    if target.exists() or intent_path(target).exists():
        # The original intent freezes the considered-review set. A later
        # independent stage must not change what this retry claims it saw.
        write_json(receipt, value, immutable=True)
        write_json(folder / 'reviews' / (rid + '.supplemental.json'), declaration, immutable=True)
        return accept_review(job_path, record_path, audit_draft, receipt)
    # Validation happens before installing the derived receipt. Do not leave a
    # false new notes file behind: the receipt references the actual old file.
    initial = folder / 'initial.json'
    others = [p for p in review_paths(folder) if p.name != rid + '.review.json']
    draft['considered_reviews'] = binding(others)
    audit = quality.bind_audit(draft, source, initial, run / 'snapshot/grading_spec.json', kind='review')
    # Validate with an in-memory receipt via a private draft, then install only
    # exact immutable bytes. A failed attempt remains an explicit draft.
    receipt_draft = folder / 'reviews' / (rid + '.supplemental.receipt.draft.json')
    write_json(receipt_draft, value)
    audit['notes_receipt_sha256'] = sha(receipt_draft)
    known = [read(p) for p in others]
    records.validate_review(source, initial, records.load_config(run / 'snapshot/assignment.json', scope=run / 'run_scope.json'), other_reviews=others)
    quality.validate_audit(audit, source, initial, run / 'snapshot/grading_spec.json',
                           read(run / 'snapshot/assignment.json'), all_reviews=known + [review], receipt_path=receipt_draft)
    write_json(receipt, value, immutable=True)
    write_json(folder / 'reviews' / (rid + '.supplemental.json'), declaration, immutable=True)
    return accept_review(job_path, record_path, audit_draft, receipt)


def needs_review(initial, phase='production'):
    # Real zero-unit errors also require independent fact/wording review.
    return phase == 'calibration' or any(q['findings'] or q['answer_state'] != 'present' or
           any(u['score_relevant'] and not u['resolved'] for u in q['uncertainties']) for q in initial['questions'])


def recompute(folder, ctx, selected, *, validated_run=None, policy_view=None, dependency_bindings=None):
    import decision_inputs
    job, run, _ = load_job(folder / 'job.json', validated_run=validated_run)
    if policy_view is None:
        policy_view = decision_inputs.capture_policy(run)
    policy_bindings = decision_inputs.subject_policy_bindings(run, folder.name, policy_view)
    members = decision_inputs.subject_members(folder)
    initial_path = folder / 'initial.json'
    observed = binding([initial_path, audit_path(initial_path), commit_path(initial_path), *members])
    decision_inputs.merge_bindings(observed, policy_bindings)

    def result(final, state):
        dependency_files = list(dict.fromkeys(dependency_paths))
        captured = {}
        for path in dependency_files:
            name = rel(path)
            captured[name] = observed[name] if name in observed else sha(path)
        decision_inputs.merge_bindings(observed, captured)
        verify_binding(observed)
        if decision_inputs.subject_members(folder) != members:
            raise ValueError('review/lifecycle input set changed during recomputation')
        if dependency_bindings is not None:
            decision_inputs.merge_bindings(dependency_bindings, captured)
        return final, state, dependency_files

    initial = records.validate_record(initial_path, ctx)
    if initial['source'] != job['source'] or initial['submission_id'] != folder.name or initial['run_id'] != run.name:
        raise ValueError('initial/job binding mismatch')
    verify_commit(initial_path)
    quality.validate_audit(audit_path(initial_path), initial_path, initial_path, run / 'snapshot/grading_spec.json', ctx.assignment)
    paths = review_paths(folder)
    reviews, dependency_paths = [], [initial_path, audit_path(initial_path), commit_path(initial_path)]
    import lifecycle
    events = lifecycle.load_events(folder, initial_path, ctx)
    adjustments = lifecycle.load_adjustments(folder, initial_path, ctx)
    dependency_paths += lifecycle.dependencies(events + adjustments)
    for path in events + adjustments:
        decision_inputs.merge_bindings(observed, read(commit_path(path))['bindings'])
    all_paths = all_review_paths(folder)
    decision_inputs.check_review_subjects(folder)
    for inactive in set(all_paths) - set(paths):
        rid = safe_id(read(inactive)['review_id'])
        dependency_paths += decision_inputs.review_bundle_members(folder, rid)
        supplemental = folder / 'reviews' / (rid + '.supplemental.json')
        receipt = folder / 'reviews' / (rid + '.notes.receipt.json')
        declared = read(receipt).get('supplemental') if receipt.exists() else None
        if (supplemental.exists() or declared is not None) and (declared is None or read(supplemental) != declared):
            raise ValueError('supplemental declaration/receipt mismatch')
    for path in paths:
        verify_commit(path)
        audit, known = review_context(path, folder)
        review = records.validate_review(path, initial_path, ctx, other_reviews=[p for p in paths if p != path])
        receipt = folder / 'reviews' / (review['review_id'] + '.notes.receipt.json')
        quality.validate_audit(audit, path, initial_path, run / 'snapshot/grading_spec.json', ctx.assignment,
                               all_reviews=known + [review], receipt_path=receipt)
        intent = intent_path(path)
        if intent.exists() and read(intent) != {'subject_sha256': observed[rel(path)], 'audit': audit}:
            raise ValueError('review intent does not match the accepted subject and audit')
        reviews.append(review)
        dependency_paths += [path, audit_path(path), commit_path(path), receipt]
        receipt_data = read(receipt)
        decision_inputs.merge_bindings(observed, receipt_data['bindings'])
        dependency_paths += [resolve(p) for p in receipt_data['bindings']]
        supplemental = folder / 'reviews' / (review['review_id'] + '.supplemental.json')
        if supplemental.exists() or 'supplemental' in receipt_data:
            if read(supplemental) != receipt_data.get('supplemental'):
                raise ValueError('supplemental declaration/receipt mismatch')
            dependency_paths.append(supplemental)
    rulings = folder / 'teacher_rulings.json'
    provenance = folder / 'teacher_rulings.provenance.json'
    if rulings.exists() or provenance.exists():
        p = read(provenance)
        verify_binding(p['bindings'])
        if p['bindings'].get(rel(rulings)) != sha(rulings):
            raise ValueError('ruling provenance mismatch')
        decision_inputs.merge_bindings(observed, p['bindings'])
        dependency_paths += [rulings, provenance] + [resolve(p) for p in p['bindings']]
    else:
        rulings = None
    if set(decision_inputs.subject_decision_members(folder)) - set(dependency_paths):
        raise ValueError('orphan or unregistered submission decision artifact')
    must = needs_review(initial, ctx.phase) or (selected is not None and folder.name in selected)
    if must and not any(set(r['questions_reviewed']) == set(ctx.assignment['question_ids']) for r in reviews):
        return result(None, 'needs_review')
    if selected is None:
        return result(None, 'awaits_sampling')
    dependency_paths.append(run / 'clean_review_selection.json')
    dependency_paths += [resolve(p) for p in policy_bindings]
    if any(folder.name in case['affected_submission_ids'] for case in policy_view['pending']):
        return result(None, 'needs_human')
    final = records.finalize_record(initial_path, all_paths, rulings, ctx, events=events, adjustments=adjustments)
    # Close zero-unit observations too; old core deliberately permits not_required.
    for q in final['questions']:
        if any(f['review_state'] == 'not_required' for f in q['findings']):
            return result(None, 'needs_zero_unit_review')
    confirmed = {f['finding_id']: (q['question_id'], f) for q in final['questions'] for f in q['findings']
                 if f['review_state'] == 'confirmed'}
    links = []
    for p in [audit_path(initial_path)] + [audit_path(p) for p in paths]:
        for link in read(p).get('causal_links', []):
            if link['upstream'] in confirmed and link['downstream'] in confirmed and not any(
                    x['upstream'] == link['upstream'] and x['downstream'] == link['downstream'] for x in links):
                links.append(link)
    quality.validate_causality(confirmed, links)
    dependency_paths += [run / 'snapshot/grading_spec.json', run / 'snapshot_manifest.json']
    return result(final, final['release']['state'])


def clean_selection(run, ctx, entries):
    """Compute a selection only from valid, accepted initials; never write."""
    clean = []
    for entry in entries:
        folder = resolve(entry['output_dir'])
        load_job(folder / 'job.json', validated_run=(run, ctx, entries))
        verify_commit(folder / 'initial.json')
        initial = records.validate_record(folder / 'initial.json', ctx)
        quality.validate_audit(audit_path(folder / 'initial.json'), folder / 'initial.json', folder / 'initial.json',
                               run / 'snapshot/grading_spec.json', ctx.assignment)
        if not needs_review(initial, ctx.phase):
            clean.append(entry['submission_id'])
    policy = ctx.assignment['review_policy']
    count = min(len(clean), max(policy['no_deduction_sample_min'], math.ceil(len(clean) * float(policy['no_deduction_sample_fraction']))))
    ranked = sorted(clean, key=lambda sid: hashlib.sha256((run.name + '\n' + sid).encode('utf-8')).hexdigest())
    selection = {'seed': run.name, 'eligible_count': len(clean), 'count': count, 'selected_ids': ranked[:count],
                 'algorithm': 'SHA256(run_id + newline + submission_id) ascending',
                 'initial_bindings': binding([resolve(e['output_dir']) / 'initial.json' for e in entries])}
    return selection


def sampling_status(run, ctx, entries):
    """A failed sample binding blocks confirmation, not the per-student scan."""
    path = run / 'clean_review_selection.json'
    if not path.exists():
        return None, {'state': 'awaits_all_initials'}
    try:
        sample = read(path)
        verify_binding(sample['initial_bindings'])
        if sample != clean_selection(run, ctx, entries):
            raise ValueError('clean sample does not match the frozen policy and accepted initials')
        return set(sample['selected_ids']), {'state': 'selected'}
    except Exception as exc:
        return None, {'state': 'invalid', 'error': type(exc).__name__ + ': ' + str(exc)}


def require_selection(run, ctx, entries):
    selected, status = sampling_status(run, ctx, entries)
    if selected is None:
        raise ValueError('valid clean sample required: ' + status.get('error', status['state']))
    return selected


def select_clean(run_path):
    run, ctx, entries = load_run(run_path)
    selection = clean_selection(run, ctx, entries)
    write_json(run / 'clean_review_selection.json', selection, immutable=True)
    return selection


def scan(run_path, *, write=False):
    import decision_inputs
    loaded = load_run(run_path)
    run, ctx, entries = loaded
    policy_members = decision_inputs.policy_members(run)
    policy_view = decision_inputs.capture_policy(run)
    selected, sampling = sampling_status(run, ctx, entries)
    states = []
    for entry in entries:
        folder = resolve(entry['output_dir'])
        item = {'submission_id': entry['submission_id'], 'source_path': entry['source_path'], 'state': 'queued'}
        try:
            if entry.get('technical_error'):
                raise ValueError(entry['technical_error'])
            job, _, _ = load_job(folder / 'job.json', validated_run=loaded)
            if not (folder / 'initial.json').exists():
                decision_inputs.check_review_subjects(folder)
                if decision_inputs.subject_decision_members(folder):
                    raise ValueError('submission decision artifacts require an accepted initial')
                item['state'] = 'prepared' if (folder / 'pages/prepared.json').exists() else 'queued'
                if item['state'] == 'prepared':
                    load_prepared(folder, job['page_count'])
            else:
                expected = {}
                final, state, _ = recompute(folder, ctx, selected, validated_run=loaded,
                                            policy_view=policy_view, dependency_bindings=expected)
                item['state'] = 'sampling_invalid' if state == 'awaits_sampling' and sampling['state'] == 'invalid' else state
                if state == 'awaits_sampling':
                    item['pending'] = sampling.get('error', '建立有效抽样选择并完成必要复核后才能确认分数')
                if state == 'needs_human' and final is None:
                    item['pending'] = [{'case_id': c['case_id'], 'question_ids': c['question_ids'],
                        'description': c.get('question', c.get('summary', '评分边界等待实际人工回复'))}
                        for c in policy_view['pending'] if folder.name in c['affected_submission_ids']]
                if final is not None:
                    item.update(score=final['release']['score'], name=final['identity']['name'], student_id=final['identity']['student_id'])
                    oldpath = folder / 'final.json'
                    if not oldpath.exists():
                        item['state'] = 'needs_finalize'
                    if oldpath.exists():
                        old, old_digest = decision_inputs.read_bound(oldpath)
                        try:
                            import lifecycle
                            records.validate_record(old, ctx, initial=folder / 'initial.json', reviews=all_review_paths(folder),
                                rulings=folder / 'teacher_rulings.json' if (folder / 'teacher_rulings.json').exists() else None,
                                events=lifecycle.load_events(folder, folder / 'initial.json', ctx),
                                adjustments=lifecycle.load_adjustments(folder, folder / 'initial.json', ctx))
                            reusable = True
                        except records.ValidationError:
                            reusable = False
                        if reusable and old['questions'] == final['questions'] and old['release']['score'] == final['release']['score'] and old['release']['review_records'] == final['release']['review_records']:
                            final = old
                        else:
                            item['state'] = 'stale_final'
                        if reusable and not write:
                            try:
                                ledger_path = folder / 'final_dependencies.json'
                                ledger, ledger_digest = decision_inputs.read_bound(ledger_path)
                                verify_binding(ledger['bindings'])
                                verify_binding({rel(oldpath): old_digest, rel(ledger_path): ledger_digest})
                                if ledger['final_sha256'] != old_digest or ledger['bindings'] != expected:
                                    item['state'] = 'stale_final'
                            except (OSError, ValueError, KeyError):
                                item['state'] = 'stale_final'
                    if write:
                        from common import archive
                        verify_binding(expected)
                        if not oldpath.exists() or read(oldpath) != final:
                            archive(oldpath)
                            write_json(oldpath, final)
                        write_json(folder / 'final_dependencies.json', {'bindings': expected, 'final_sha256': sha(oldpath)})
                        item['state'] = final['release']['state']
                    if final['release']['state'] == 'needs_human':
                        item['pending'] = [{'question_id': q['question_id'], 'description': u['description'], 'regions': u['region_ids']}
                                           for q in final['questions'] for u in q['uncertainties'] if u['score_relevant'] and not u['resolved']]
        except Exception as exc:
            item.update(state='missing_invalid_or_stale', error=type(exc).__name__ + ': ' + str(exc))
        states.append(item)
    verify_binding(policy_view['bindings'])
    if decision_inputs.policy_members(run) != policy_members:
        raise ValueError('policy case input set changed during run scan')
    counts = {state: sum(s['state'] == state for s in states) for state in sorted({s['state'] for s in states})}
    result = {'run_id': run.name, 'phase': ctx.phase, 'counts': counts, 'submissions': states,
              'clean_sampling': sampling['state'], 'sampling': sampling, 'read_only': not write}
    if write:
        write_json(run / 'status.json', result)
    return result
