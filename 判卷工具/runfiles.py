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


def load_run(path):
    run = resolve(path)
    manifest = read(run / 'snapshot_manifest.json')
    verify_binding(manifest['frozen_files'])
    verify_binding(manifest['code_hashes'])
    ctx = records.load_config(run / 'snapshot/assignment.json', scope=run / 'run_scope.json', agent_id='controller')
    entries = [json.loads(line) for line in (run / 'manifest.jsonl').read_text(encoding='utf-8').splitlines() if line.strip()]
    if len({e['submission_id'] for e in entries}) != len(entries):
        raise ValueError('duplicate manifest submission')
    allowed = set(ctx.scope['selection']['files'])
    if {e['source_path'] for e in entries} != allowed:
        raise ValueError('manifest/scope mismatch')
    return run, ctx, entries


def load_job(path):
    path = resolve(path)
    job = read(path)
    run = path.parent.parent.parent
    _, ctx, entries = load_run(run)
    if path.parent.name != job['submission_id'] or rel(path.parent) != job['output_dir']:
        raise ValueError('job/output mismatch')
    if not any(e['submission_id'] == job['submission_id'] for e in entries):
        raise ValueError('unknown job')
    if job['assignment_id'] != ctx.assignment['assignment_id'] or job['run_id'] != run.name:
        raise ValueError('job run/assignment mismatch')
    if sha(resolve(job['source']['path'])) != job['source']['sha256']:
        raise ValueError('source PDF changed; create a new input version/run')
    return job, run, ctx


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
              'long_edge_px': edge, 'annots': True, 'page_count': job['page_count']}
    done = pages / 'prepared.json'
    if done.exists():
        old = read(done)
        if old['parameters'] == params:
            verify_binding(old['files'])
            return {'submission_id': job['submission_id'], 'state': 'prepared', 'cache': 'verified'}
        if (folder / 'initial.json').exists():
            raise ValueError('render parameters changed after judgment; preserve old evidence and start a new run')
    pages.mkdir(exist_ok=True)
    files = []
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
    write_json(done, {'parameters': params, 'files': binding(files)})
    return {'submission_id': job['submission_id'], 'state': 'prepared', 'pages': job['page_count'], 'cache': 'rendered, not yet viewed'}


def commit_path(subject):
    return subject.with_name(subject.stem + '.commit.json')


def audit_path(subject):
    return subject.with_name(subject.stem + '.audit.json')


def verify_commit(subject):
    receipt = read(commit_path(subject))
    verify_binding(receipt['bindings'])
    expected = {rel(subject), rel(audit_path(subject))}
    if set(receipt['bindings']) != expected:
        raise ValueError('stage commit does not bind subject and audit')


def review_paths(folder):
    return sorted((folder / 'reviews').glob('*.review.json'))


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
    record = records.validate_record(source, ctx)
    if record['stage'] != 'initial' or record['submission_id'] != job['submission_id'] or record['run_id'] != job['run_id']:
        raise ValueError('initial identity/run mismatch')
    if record['source'] != job['source'] or record['reading']['page_count'] != job['page_count']:
        raise ValueError('initial source/page count mismatch')
    verify_binding(read(folder / 'pages/prepared.json')['files'])
    validate_images(folder, record['reading']['images_viewed'], job['page_count'])
    audit = quality.bind_audit(read(resolve(audit_draft)), source, source, run / 'snapshot/grading_spec.json', kind='initial')
    quality.validate_audit(audit, source, source, run / 'snapshot/grading_spec.json', ctx.assignment)
    target = folder / 'initial.json'
    write_bytes(target, source.read_bytes(), immutable=True)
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
    notes = read(resolve(notes_path))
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
    write_bytes(target, resolve(notes_path).read_bytes(), immutable=True)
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
    review = read(source)
    rid = safe_id(review['review_id'])
    target = folder / 'reviews' / (rid + '.review.json')
    if receipt != folder / 'reviews' / (rid + '.notes.receipt.json'):
        raise ValueError('notes receipt/review ID mismatch')
    others = [p for p in review_paths(folder) if p != target]
    records.validate_review(source, initial, ctx, other_reviews=others)
    validate_images(folder, review['images_viewed'], job['page_count'] if set(review['questions_reviewed']) == set(ctx.assignment['question_ids']) else None)
    draft = read(resolve(audit_draft))
    if target.exists():
        # Idempotent commit repair uses exactly the originally considered reviews.
        draft['considered_reviews'] = read(audit_path(target)).get('considered_reviews', {})
        known = [read(resolve(p)) for p in draft['considered_reviews']]
    else:
        draft['considered_reviews'] = binding(others)
        known = [read(p) for p in others]
    audit = quality.bind_audit(draft, source, initial, run / 'snapshot/grading_spec.json', kind='review', receipt=receipt)
    quality.validate_audit(audit, source, initial, run / 'snapshot/grading_spec.json', ctx.assignment,
                           all_reviews=known + [review], receipt_path=receipt)
    write_bytes(target, source.read_bytes(), immutable=True)
    write_json(audit_path(target), audit, immutable=True)
    if not commit_path(target).exists():
        write_json(commit_path(target), {'accepted_at': now(), 'bindings': binding([target, audit_path(target)])}, immutable=True)
    return {'submission_id': job['submission_id'], 'stage': 'review', 'state': 'accepted', 'path': rel(target)}


def needs_review(initial, phase='production'):
    # Real zero-unit errors also require independent fact/wording review.
    return phase == 'calibration' or any(q['findings'] or q['answer_state'] != 'present' or
           any(u['score_relevant'] and not u['resolved'] for u in q['uncertainties']) for q in initial['questions'])


def recompute(folder, ctx, selected):
    job, run, _ = load_job(folder / 'job.json')
    initial_path = folder / 'initial.json'
    initial = records.validate_record(initial_path, ctx)
    if initial['source'] != job['source'] or initial['submission_id'] != folder.name or initial['run_id'] != run.name:
        raise ValueError('initial/job binding mismatch')
    verify_commit(initial_path)
    quality.validate_audit(audit_path(initial_path), initial_path, initial_path, run / 'snapshot/grading_spec.json', ctx.assignment)
    paths = review_paths(folder)
    reviews, dependency_paths = [], [initial_path, audit_path(initial_path), commit_path(initial_path)]
    for path in paths:
        verify_commit(path)
        audit, known = review_context(path, folder)
        review = records.validate_review(path, initial_path, ctx, other_reviews=[p for p in paths if p != path])
        receipt = folder / 'reviews' / (review['review_id'] + '.notes.receipt.json')
        quality.validate_audit(audit, path, initial_path, run / 'snapshot/grading_spec.json', ctx.assignment,
                               all_reviews=known + [review], receipt_path=receipt)
        reviews.append(review)
        dependency_paths += [path, audit_path(path), commit_path(path), receipt]
        dependency_paths += [resolve(p) for p in read(receipt)['bindings']]
    must = needs_review(initial, ctx.phase) or folder.name in selected
    if must and not any(set(r['questions_reviewed']) == set(ctx.assignment['question_ids']) for r in reviews):
        return None, 'needs_review', dependency_paths
    rulings = folder / 'teacher_rulings.json'
    if rulings.exists():
        provenance = folder / 'teacher_rulings.provenance.json'
        p = read(provenance)
        verify_binding(p['bindings'])
        if p['bindings'].get(rel(rulings)) != sha(rulings):
            raise ValueError('ruling provenance mismatch')
        dependency_paths += [rulings, provenance] + [resolve(p) for p in p['bindings']]
    else:
        rulings = None
    final = records.finalize_record(initial_path, paths, rulings, ctx)
    # Close zero-unit observations too; old core deliberately permits not_required.
    for q in final['questions']:
        if any(f['review_state'] == 'not_required' for f in q['findings']):
            return None, 'needs_zero_unit_review', dependency_paths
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
    return final, final['release']['state'], list(dict.fromkeys(dependency_paths))


def select_clean(run_path):
    run, ctx, entries = load_run(run_path)
    clean = []
    for entry in entries:
        folder = resolve(entry['output_dir'])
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
    write_json(run / 'clean_review_selection.json', selection, immutable=True)
    return selection


def scan(run_path, *, write=False):
    run, ctx, entries = load_run(run_path)
    sampling = run / 'clean_review_selection.json'
    selected = set()
    if sampling.exists():
        sample = read(sampling)
        verify_binding(sample['initial_bindings'])
        selected = set(sample['selected_ids'])
    states = []
    for entry in entries:
        folder = resolve(entry['output_dir'])
        item = {'submission_id': entry['submission_id'], 'source_path': entry['source_path'], 'state': 'queued'}
        try:
            if entry.get('technical_error'):
                raise ValueError(entry['technical_error'])
            load_job(folder / 'job.json')
            if not (folder / 'initial.json').exists():
                item['state'] = 'prepared' if (folder / 'pages/prepared.json').exists() else 'queued'
                if item['state'] == 'prepared':
                    verify_binding(read(folder / 'pages/prepared.json')['files'])
            else:
                final, state, deps = recompute(folder, ctx, selected)
                item['state'] = state
                if final is not None:
                    item.update(score=final['release']['score'], name=final['identity']['name'], student_id=final['identity']['student_id'])
                    oldpath = folder / 'final.json'
                    if not oldpath.exists():
                        item['state'] = 'needs_finalize'
                    if oldpath.exists():
                        old = read(oldpath)
                        try:
                            records.validate_record(old, ctx, initial=folder / 'initial.json', reviews=review_paths(folder),
                                                    rulings=folder / 'teacher_rulings.json' if (folder / 'teacher_rulings.json').exists() else None)
                            reusable = True
                        except records.ValidationError:
                            reusable = False
                        if reusable and old['questions'] == final['questions'] and old['release']['score'] == final['release']['score'] and old['release']['review_records'] == final['release']['review_records']:
                            final = old
                        else:
                            item['state'] = 'stale_final'
                        if reusable and not write:
                            try:
                                ledger = read(folder / 'final_dependencies.json')
                                verify_binding(ledger['bindings'])
                                if ledger['final_sha256'] != sha(oldpath) or set(ledger['bindings']) != {rel(p) for p in deps}:
                                    item['state'] = 'stale_final'
                            except (OSError, ValueError, KeyError):
                                item['state'] = 'stale_final'
                    if write:
                        from common import archive
                        if not oldpath.exists() or read(oldpath) != final:
                            archive(oldpath)
                            write_json(oldpath, final)
                        write_json(folder / 'final_dependencies.json', {'bindings': binding(deps), 'final_sha256': sha(oldpath)})
                        item['state'] = final['release']['state']
                    if final['release']['state'] == 'needs_human':
                        item['pending'] = [{'question_id': q['question_id'], 'description': u['description'], 'regions': u['region_ids']}
                                           for q in final['questions'] for u in q['uncertainties'] if u['score_relevant'] and not u['resolved']]
        except Exception as exc:
            item.update(state='missing_invalid_or_stale', error=type(exc).__name__ + ': ' + str(exc))
        states.append(item)
    counts = {state: sum(s['state'] == state for s in states) for state in sorted({s['state'] for s in states})}
    result = {'run_id': run.name, 'phase': ctx.phase, 'counts': counts, 'submissions': states,
              'clean_sampling': 'selected' if sampling.exists() else 'awaits_all_initials', 'read_only': not write}
    if write:
        write_json(run / 'status.json', result)
    return result
