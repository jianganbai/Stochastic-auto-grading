"""Combine an explicit effective selection across closed, locally released runs."""
from decimal import Decimal
from pathlib import Path
import hashlib
import json
import os
import re
from urllib.parse import quote

from common import ROOT, resolve, rel, read, sha, verify_binding, binding, write_json, write_bytes, write_csv, safe_id
from decision_inputs import (capture_policy, merge_bindings, policy_members, read_bound, require_covered,
                             run_members, subject_decision_members, subject_policy_bindings)
from frozen_runtime import ensure_supported_decisions, query, select_archive, verify_for_run
from reporting import detail_tables, display_plan, DETAIL_FIELDS, STAT_FIELDS


def policy_signature(run):
    return scoring_signature(read(run / 'snapshot/assignment.json'), read(run / 'snapshot/grading_spec.json'))


def scoring_signature(assignment, spec):
    value = {'assignment_id': assignment['assignment_id'], 'question_ids': assignment['question_ids'],
             'scoring': assignment['scoring'], 'problem_sha256': assignment['problem_source']['sha256'],
             'requirements': spec['requirements'], 'deduction_rules': spec['deduction_rules']}
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def membership(run):
    return run_members(run)


def general_policy_signature(run, status_query=query, *, state=None):
    if state is None:
        state = status_query(run, 'policy-status') if policy_members(run) else {'patterns': []}
    semantics = [{k: pattern[k] for k in ('question_ids', 'scope_kind', 'applicability',
                  'outcome', 'deduction_units', 'paired_examples')}
                 for pattern in state['patterns'] if pattern['scope_kind'] == 'general']
    payload = sorted(json.dumps(value, sort_keys=True, ensure_ascii=False) for value in semantics)
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode()).hexdigest()


def require_equivalence(spec, rubric_fingerprints, general_fingerprints):
    if len(rubric_fingerprints) > 1 or len(general_fingerprints) > 1:
        if not spec.get('policy_equivalence_note') or not spec.get('policy_evidence_paths'):
            raise ValueError('different rubric bytes or effective general policies require explicit equivalence context and evidence')
        return [resolve(p) for p in spec['policy_evidence_paths']]
    return []


def aggregate(selection_path, *, write=False, resume=False):
    """Preflight by default; --write commits a new version, never overwrites one."""
    selection_path = resolve(selection_path)
    spec, selection_digest = read_bound(selection_path)
    return _aggregate(spec, {rel(selection_path): selection_digest}, write=write, resume=resume)


def preflight_selection(selection):
    return _aggregate(selection, {}, write=False, resume=False)


def _aggregate(spec, selection_binding, *, write, resume):
    if spec.get('schema_version') != '1.0' or not isinstance(spec.get('members'), list) or not spec['members']:
        raise ValueError('aggregation needs a nonempty explicit members list')
    if not isinstance(spec.get('authorization_note'), str) or not spec['authorization_note'].strip():
        raise ValueError('record the actual authorization and effective version selection')
    target = resolve(spec['output_dir'])
    if not target.is_relative_to(ROOT / 'output') or target == ROOT / 'output':
        raise ValueError('aggregate output must be a new directory below output')
    if write and target.exists() and not resume:
        raise ValueError('preserve an existing aggregate delivery; choose a new output directory')
    runs, signatures, fingerprints, general_fingerprints, memberships, policy_states = {}, set(), set(), set(), {}, {}
    source_paths, source_hashes, identities, ids = set(), set(), set(), set()
    captured = dict(selection_binding)
    if 'base_delivery' in spec:
        base = spec['base_delivery']
        merge_bindings(captured, {rel(resolve(base['path'])): base['sha256']})
    items, summary, pdfs, filenames = [], [], [], set()
    effective_members = []
    assignment = None
    for member in spec['members']:
        run = resolve(member['run'])
        sid = safe_id(member['submission_id'])
        key = (rel(run), sid)
        if key in ids:
            raise ValueError('duplicate selected run/submission')
        ids.add(key)
        if run not in runs:
            memberships[run] = membership(run)
            ensure_supported_decisions(run)
            runtime_archive = select_archive(run)
            policy_states[run] = capture_policy(run, archived=runtime_archive is not None)
            merge_bindings(captured, policy_states[run]['bindings'])
            report = query(run)
            states = {s['submission_id']: s for s in report['submissions']}
            snapshot = run / 'snapshot_manifest.json'
            frozen, snapshot_digest = read_bound(snapshot)
            verify_binding(frozen['frozen_files'])
            merge_bindings(captured, {rel(snapshot): snapshot_digest, **frozen['frozen_files']})
            assignment_path, grading_path = run / 'snapshot/assignment.json', run / 'snapshot/grading_spec.json'
            context, _ = read_bound(assignment_path, captured[rel(assignment_path)])
            grading, _ = read_bound(grading_path, captured[rel(grading_path)])
            if assignment is not None and context['assignment_id'] != assignment['assignment_id']:
                raise ValueError('cannot combine different assignments')
            assignment = assignment or context
            signatures.add(scoring_signature(context, grading))
            fingerprints.add(context['rubric']['sha256'])
            general_fingerprints.add(general_policy_signature(run, query, state=policy_states[run]))
            release_root = ROOT / 'output' / context['assignment_id'] / run.name / 'production'
            explicit = member.get('release')
            if explicit:
                release_path = resolve(explicit)
                expected_release = member.get('release_sha256')
                if not expected_release:
                    raise ValueError('explicit native release must include its SHA-256')
            else:
                pointer_path = release_root / 'current.json'
                pointer, pointer_digest = read_bound(pointer_path)
                merge_bindings(captured, {rel(pointer_path): pointer_digest})
                release_path = resolve(pointer['directory']) / 'release.json'
                expected_release = pointer['release_sha256']
            if release_path.name != 'release.json' or release_path.parent.parent != release_root or release_path.parent.name.startswith('.'):
                raise ValueError('native release must be a committed production version')
            release, release_digest = read_bound(release_path, expected_release)
            if release['state'] != 'local_delivery_checked' or release['plan']['run'] != rel(run) or release['plan']['phase'] != 'production':
                raise ValueError('current native release does not match run')
            verify_binding(release['files'])
            merge_bindings(captured, release['files'])
            merge_bindings(captured, verify_for_run(run, release['plan']['bindings'], root=ROOT))
            merge_bindings(captured, {rel(release_path): release_digest})
            released_students = {s['submission_id']: s for s in release['plan']['students']}
            if len(released_students) != len(release['plan']['students']):
                raise ValueError('duplicate student in native release')
            runs[run] = (states, released_students, release['plan']['bindings'], release_path, release_digest, explicit)
        states, released_students, release_bindings, release_path, release_digest, explicit = runs[run]
        if member.get('release') != explicit or (explicit and member.get('release_sha256') != release_digest):
            raise ValueError('selected members disagree on the native release for one run')
        if sid not in states or states[sid]['state'] not in {'ready', 'final'} or sid not in released_students:
            raise ValueError('every selected submission needs a closed current final and native release: ' + sid)
        folder = run / 'submissions' / sid
        final_path = folder / 'final.json'
        qa_path = folder / 'qa.json'
        ledger_path = folder / 'final_dependencies.json'
        final, final_digest = read_bound(final_path, release_bindings[rel(final_path)])
        qa, qa_digest = read_bound(qa_path, release_bindings[rel(qa_path)])
        ledger, ledger_digest = read_bound(ledger_path, release_bindings[rel(ledger_path)])
        if ledger['final_sha256'] != final_digest:
            raise ValueError('final dependency ledger does not match final bytes')
        final_deps = ledger['bindings']
        require_covered(final_deps, binding(subject_decision_members(folder)))
        require_covered(final_deps, subject_policy_bindings(run, sid, policy_states[run]))
        for expected in ({rel(final_path): final_digest, rel(qa_path): qa_digest, rel(ledger_path): ledger_digest},
                         verify_for_run(run, final_deps, root=ROOT), verify_for_run(run, qa['bindings'], root=ROOT)):
            merge_bindings(captured, expected)
        if qa.get('status') != 'passed' or qa.get('all_pages_actually_viewed') is not True or qa.get('issues'):
            raise ValueError('current passing full-page QA is required')
        if any(release_bindings.get(p) != h for p, h in qa['bindings'].items()):
            raise ValueError('native release must bind every current QA dependency')
        source = (final['source']['path'], final['source']['sha256'])
        if resolve(source[0]) in source_paths or source[1] in source_hashes or final['identity']['student_id'] in identities:
            raise ValueError('duplicate source or student: select its one effective version explicitly')
        if final['identity']['status'] != 'confirmed' or sha(resolve(source[0])) != source[1]:
            raise ValueError('source or identity changed')
        source_paths.add(resolve(source[0]))
        source_hashes.add(source[1])
        identities.add(final['identity']['student_id'])
        native = released_students[sid]
        if native['sha256'] != sha(folder / 'feedback.pdf') or Decimal(native['score']) != Decimal(final['release']['score']):
            raise ValueError('native release score/PDF changed')
        native_pdf = release_path.parent / native['filename']
        if native_pdf.parent != release_path.parent or captured.get(rel(native_pdf)) != native['sha256']:
            raise ValueError('native release must bind the delivered PDF')
        plan = display_plan(folder)
        items.append((final, plan))
        summary.append(dict(submission_id=sid, student_id=final['identity']['student_id'], name=final['identity']['name'],
            state='ready', confirmed_score=final['release']['score'], source_path=source[0], effective_run_id=run.name))
        basename = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', final['identity']['student_id'] + '_' + final['identity']['name'])[:100]
        filename = basename + '_' + sid + '_反馈.pdf'
        if filename.casefold() in filenames:
            raise ValueError('cleaned aggregate feedback filename collision')
        filenames.add(filename.casefold())
        pdfs.append((folder / 'feedback.pdf', filename, native['sha256']))
        effective_members.append({'run': rel(run), 'submission_id': sid, 'release': rel(release_path),
            'release_sha256': release_digest, 'student_id': final['identity']['student_id'],
            'source_path': source[0], 'source_sha256': source[1], 'filename': filename})
        merge_bindings(captured, {rel(resolve(source[0])): source[1]})
    if len(signatures) != 1:
        raise ValueError('different mathematical requirements or scoring policies cannot be combined')
    merge_bindings(captured, binding(require_equivalence(spec, fingerprints, general_fingerprints)))
    details, stats = detail_tables(items, assignment)
    verify_binding(captured)
    if any(membership(run) != paths for run, paths in memberships.items()):
        raise ValueError('new decision or policy appeared during aggregation; recheck the effective selection')
    result = {'write': write, 'effective_submissions': len(items), 'error_occurrences': len(details),
              'output_dir': rel(target), 'policy_signature': next(iter(signatures)), 'pending': 0}
    if not write:
        return result
    transaction = {'selection': next(iter(selection_binding)), 'bindings': captured, 'members': effective_members,
                   'policy_signature': result['policy_signature'], 'effective_submissions': len(items)}
    if target.exists():
        proof = read(target / 'delivery_provenance.json')
        if any(proof.get(key) != value for key, value in transaction.items()):
            raise ValueError('existing aggregate transaction has different inputs')
        verify_binding({rel(target / path): digest for path, digest in proof['files'].items()})
        result['verified_files'] = len(proof['files'])
        return result
    stage = target.with_name('.staging-' + target.name)
    if stage.exists() and not resume:
        raise ValueError('staging exists; preserve it and choose a new aggregate version')
    stage.mkdir(parents=True, exist_ok=True)
    # All resolved paths remain in the workspace and under the intended output root.
    if not stage.resolve().is_relative_to(ROOT / 'output'):
        raise ValueError('aggregate stage leaves output')
    planned = stage / 'transaction.json'
    if not planned.exists() and any(stage.iterdir()):
        raise ValueError('aggregate staging without transaction')
    write_json(planned, transaction, immutable=True)
    expected_names = {'transaction.json', 'summary.csv', 'findings_detail.csv', 'question_statistics.csv',
                      'needs_human.csv', 'delivery_provenance.json', 'index.md'}
    expected_names.update('学生反馈/' + filename for _, filename, _ in pdfs)
    if {p.relative_to(stage).as_posix() for p in stage.rglob('*') if p.is_file()} - expected_names:
        raise ValueError('unexpected file in aggregate staging')
    write_csv(stage / 'summary.csv', summary, ['submission_id', 'student_id', 'name', 'state', 'confirmed_score', 'source_path', 'effective_run_id'])
    write_csv(stage / 'findings_detail.csv', details, DETAIL_FIELDS)
    write_csv(stage / 'question_statistics.csv', stats, STAT_FIELDS)
    write_csv(stage / 'needs_human.csv', [], ['submission_id', 'state', 'details'])
    lines = ['# 学生反馈', '', '[成绩总表](summary.csv) · [逐题扣分统计](question_statistics.csv)', '',
             '| 学号 | 姓名 | 得分 | PDF |', '| --- | --- | ---: | --- |']
    for row, (_, filename, _) in sorted(zip(summary, pdfs), key=lambda item: item[0]['student_id']):
        cells = [row['student_id'], row['name'], row['confirmed_score'], '[反馈](' + quote('学生反馈/' + filename) + ')']
        lines.append('| ' + ' | '.join(c.replace('|', '\\|').replace('\n', ' ') for c in cells) + ' |')
    write_bytes(stage / 'index.md', ('\n'.join(lines) + '\n').encode('utf-8'), immutable=True)
    for source, filename, expected in pdfs:
        data = source.read_bytes()
        if hashlib.sha256(data).hexdigest() != expected:
            raise ValueError('feedback PDF changed during aggregate copy')
        write_bytes(stage / '学生反馈' / filename, data, immutable=True)
    verify_binding(captured)
    if any(membership(run) != paths for run, paths in memberships.items()):
        raise ValueError('decision membership changed before aggregate commit')
    proof = {'schema_version': '1.0', **transaction,
             'files': {name: sha(stage / name) for name in sorted(expected_names - {'delivery_provenance.json'})}}
    write_json(stage / 'delivery_provenance.json', proof, immutable=True)
    verify_binding(captured)
    if any(membership(run) != paths for run, paths in memberships.items()):
        raise ValueError('decision membership changed before aggregate commit')
    os.replace(stage, target)
    result['verified_files'] = len(proof['files'])
    return result
