"""Combine an explicit effective selection across closed, locally released runs."""
from decimal import Decimal
from pathlib import Path
import hashlib
import json
import os
import re

from common import ROOT, resolve, rel, read, sha, verify_binding, binding, write_json, write_bytes, write_csv, safe_id
from frozen_runtime import query, select_archive, verify_for_run
from reporting import detail_tables, display_plan, DETAIL_FIELDS, STAT_FIELDS


def policy_signature(run):
    assignment = read(run / 'snapshot/assignment.json')
    spec = read(run / 'snapshot/grading_spec.json')
    value = {'assignment_id': assignment['assignment_id'], 'question_ids': assignment['question_ids'],
             'scoring': assignment['scoring'], 'problem_sha256': assignment['problem_source']['sha256'],
             'requirements': spec['requirements'], 'deduction_rules': spec['deduction_rules']}
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def membership(run):
    """New decisions must invalidate a transaction even when old files remain."""
    paths = set()
    for pattern in ('submissions/*/reviews/*.json', 'submissions/*/lifecycle/**/*.json',
                    'submissions/*/supplemental/**/*.json', 'policy_cases/**/*.json'):
        paths.update(p.relative_to(run).as_posix() for p in run.glob(pattern) if p.is_file())
    return sorted(paths)


def decision_files(run):
    patterns = ('submissions/*/lifecycle/**/*.json', 'policy_cases/**/*.json',
                'submissions/*/reviews/*.supplemental.json')
    return sorted({p for pattern in patterns for p in run.glob(pattern) if p.is_file()})


def general_policy_signature(run, status_query=query, *, state=None):
    paths = list((run / 'policy_cases').rglob('*.json'))
    if not paths:
        return hashlib.sha256(b'[]').hexdigest()
    code = read(run / 'snapshot_manifest.json')['code_hashes']
    if '判卷工具/stewardship.py' not in code:
        raise ValueError('legacy runtime cannot interpret new policy sidecars; use an explicit new-protocol run')
    state = state if state is not None else status_query(run, 'policy-status')
    semantics = [{k: pattern[k] for k in ('question_ids', 'scope_kind', 'applicability',
                  'outcome', 'deduction_units', 'paired_examples')}
                 for pattern in state['patterns'] if pattern['scope_kind'] == 'general']
    payload = sorted(json.dumps(value, sort_keys=True, ensure_ascii=False) for value in semantics)
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode()).hexdigest()


def relevant_decisions(run, folder, state):
    """Individual decisions and applicable policies, never unrelated cases."""
    sid = folder.name
    cases = {c['case_id'] for c in state.get('pending', []) + state.get('patterns', [])
             if c.get('scope_kind') == 'general' or sid in c.get('affected_submission_ids', [])}
    result = []
    for path in decision_files(run):
        if path.is_relative_to(folder):
            result.append(path)
        elif path.is_relative_to(run / 'policy_cases'):
            parts = path.relative_to(run / 'policy_cases').parts
            case_id = path.stem if parts[0] == 'catalog' else parts[0]
            if case_id in cases:
                result.append(path)
    return result


def require_equivalence(spec, rubric_fingerprints, general_fingerprints):
    if len(rubric_fingerprints) > 1 or len(general_fingerprints) > 1:
        if not spec.get('policy_equivalence_note') or not spec.get('policy_evidence_paths'):
            raise ValueError('different rubric bytes or effective general policies require explicit equivalence context and evidence')
        return [resolve(p) for p in spec['policy_evidence_paths']]
    return []


def aggregate(selection_path, *, write=False):
    """Preflight by default; --write commits a new version, never overwrites one."""
    selection_path = resolve(selection_path)
    spec = read(selection_path)
    if spec.get('schema_version') != '1.0' or not isinstance(spec.get('members'), list) or not spec['members']:
        raise ValueError('aggregation needs a nonempty explicit members list')
    if not isinstance(spec.get('authorization_note'), str) or not spec['authorization_note'].strip():
        raise ValueError('record the actual authorization and effective version selection')
    target = resolve(spec['output_dir'])
    if not target.is_relative_to(ROOT / 'output') or target == ROOT / 'output':
        raise ValueError('aggregate output must be a new directory below output')
    if write and target.exists():
        raise ValueError('preserve an existing aggregate delivery; choose a new output directory')
    runs, signatures, fingerprints, general_fingerprints, memberships, policy_states = {}, set(), set(), set(), {}, {}
    sources, identities, ids, dependencies = set(), set(), set(), [selection_path]
    items, summary, pdfs, filenames = [], [], [], set()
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
            code = read(run / 'snapshot_manifest.json')['code_hashes']
            additions = decision_files(run)
            if additions and not {'判卷工具/lifecycle.py', '判卷工具/stewardship.py'} <= set(code):
                raise ValueError('legacy runtime cannot interpret new decision sidecars; preserve them and use an explicit new-protocol run')
            report = query(run)
            states = {s['submission_id']: s for s in report['submissions']}
            context = read(run / 'snapshot/assignment.json')
            if assignment is not None and context['assignment_id'] != assignment['assignment_id']:
                raise ValueError('cannot combine different assignments')
            assignment = assignment or context
            signatures.add(policy_signature(run))
            fingerprints.add(context['rubric']['sha256'])
            policy_states[run] = (query(run, 'policy-status') if list((run / 'policy_cases').rglob('*.json'))
                                  else {'pending': [], 'patterns': []})
            general_fingerprints.add(general_policy_signature(run, query, state=policy_states[run]))
            pointer_path = ROOT / 'output' / context['assignment_id'] / run.name / 'production/current.json'
            pointer = read(pointer_path)
            released = resolve(pointer['directory'])
            release_path = released / 'release.json'
            release = read(release_path)
            if sha(release_path) != pointer['release_sha256'] or release['state'] != 'local_delivery_checked' or release['plan']['run'] != rel(run):
                raise ValueError('current native release does not match run')
            verify_binding(release['files'])
            physical_release_bindings = verify_for_run(run, release['plan']['bindings'], root=ROOT)
            released_students = {s['submission_id']: s for s in release['plan']['students']}
            runs[run] = (states, released_students, release['plan']['bindings'])
            dependencies += [run / 'snapshot_manifest.json', run / 'snapshot/assignment.json', run / 'snapshot/grading_spec.json',
                             pointer_path, release_path] + [resolve(p) for p in physical_release_bindings]
            frozen = read(run / 'snapshot_manifest.json')
            verify_binding(frozen['frozen_files'])
            dependencies += [resolve(p) for p in frozen['frozen_files']]
            runtime_archive = select_archive(run)
            if runtime_archive is not None:
                dependencies += [runtime_archive, runtime_archive.with_suffix('.json')]
        states, released_students, release_bindings = runs[run]
        if sid not in states or states[sid]['state'] not in {'ready', 'final'} or sid not in released_students:
            raise ValueError('every selected submission needs a closed current final and native release: ' + sid)
        folder = run / 'submissions' / sid
        final_path = folder / 'final.json'
        final = read(final_path)
        qa = read(folder / 'qa.json')
        final_deps = read(folder / 'final_dependencies.json')['bindings']
        relevant_sidecars = relevant_decisions(run, folder, policy_states[run])
        if any(final_deps.get(rel(p)) != sha(p) for p in relevant_sidecars):
            raise ValueError('new decision sidecar is not covered by the current final dependencies')
        physical_final = verify_for_run(run, final_deps, root=ROOT)
        dependencies += [resolve(p) for p in physical_final]
        physical_qa = verify_for_run(run, qa['bindings'], root=ROOT)
        dependencies += [resolve(p) for p in physical_qa]
        if qa.get('status') != 'passed' or qa.get('all_pages_actually_viewed') is not True or qa.get('issues'):
            raise ValueError('current passing full-page QA is required')
        if release_bindings.get(rel(folder / 'qa.json')) != sha(folder / 'qa.json') or any(release_bindings.get(p) != h for p, h in qa['bindings'].items()):
            raise ValueError('native release must bind every current QA dependency')
        source = (final['source']['path'], final['source']['sha256'])
        if source in sources or final['identity']['student_id'] in identities:
            raise ValueError('duplicate source or student: select its one effective version explicitly')
        if final['identity']['status'] != 'confirmed' or sha(resolve(source[0])) != source[1]:
            raise ValueError('source or identity changed')
        sources.add(source)
        identities.add(final['identity']['student_id'])
        native = released_students[sid]
        if native['sha256'] != sha(folder / 'feedback.pdf') or Decimal(native['score']) != Decimal(final['release']['score']):
            raise ValueError('native release score/PDF changed')
        plan = display_plan(folder)
        items.append((final, plan))
        summary.append(dict(submission_id=sid, student_id=final['identity']['student_id'], name=final['identity']['name'],
            state='ready', confirmed_score=final['release']['score'], source_path=source[0], effective_run_id=run.name))
        basename = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', final['identity']['student_id'] + '_' + final['identity']['name'])[:100]
        filename = basename + '_' + sid + '_反馈.pdf'
        if filename in filenames:
            raise ValueError('cleaned aggregate feedback filename collision')
        filenames.add(filename)
        pdfs.append((folder / 'feedback.pdf', filename))
        dependencies += [final_path, folder / 'final_dependencies.json', folder / 'qa.json', resolve(source[0])]
    if len(signatures) != 1:
        raise ValueError('different mathematical requirements or scoring policies cannot be combined')
    dependencies += require_equivalence(spec, fingerprints, general_fingerprints)
    details, stats = detail_tables(items, assignment)
    dependencies = list(dict.fromkeys(dependencies))
    current_bindings = binding(dependencies)
    if any(membership(run) != paths for run, paths in memberships.items()):
        raise ValueError('new decision or policy appeared during aggregation; recheck the effective selection')
    result = {'write': write, 'effective_submissions': len(items), 'error_occurrences': len(details),
              'output_dir': rel(target), 'policy_signature': next(iter(signatures)), 'pending': 0}
    if not write:
        return result
    stage = target.with_name('.staging-' + target.name)
    if stage.exists():
        raise ValueError('staging exists; preserve it and choose a new aggregate version')
    stage.mkdir(parents=True)
    # All resolved paths remain in the workspace and under the intended output root.
    if not stage.resolve().is_relative_to(ROOT / 'output'):
        raise ValueError('aggregate stage leaves output')
    write_csv(stage / 'summary.csv', summary, ['submission_id', 'student_id', 'name', 'state', 'confirmed_score', 'source_path', 'effective_run_id'])
    write_csv(stage / 'findings_detail.csv', details, DETAIL_FIELDS)
    write_csv(stage / 'question_statistics.csv', stats, STAT_FIELDS)
    write_csv(stage / 'needs_human.csv', [], ['submission_id', 'state', 'details'])
    for source, filename in pdfs:
        write_bytes(stage / '学生反馈' / filename, source.read_bytes(), immutable=True)
    verify_binding(current_bindings)
    if any(membership(run) != paths for run, paths in memberships.items()):
        raise ValueError('decision membership changed before aggregate commit')
    proof = {'schema_version': '1.0', 'selection': rel(selection_path), 'bindings': current_bindings,
             'effective_submissions': len(items), 'policy_signature': result['policy_signature'],
             'files': {p.relative_to(stage).as_posix(): sha(p) for p in stage.rglob('*') if p.is_file()}}
    write_json(stage / 'delivery_provenance.json', proof, immutable=True)
    verify_binding(current_bindings)
    if any(membership(run) != paths for run, paths in memberships.items()):
        raise ValueError('decision membership changed before aggregate commit')
    os.replace(stage, target)
    result['verified_files'] = len(proof['files'])
    return result
