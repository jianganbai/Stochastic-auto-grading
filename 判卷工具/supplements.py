"""Initialize and merge an explicitly authorized supplement to a published assignment."""
import hashlib
from pathlib import Path

import aggregation
from common import ROOT, read, rel, resolve, safe_id, sha, verify_binding, write_bytes, write_json
from decision_inputs import capture_policy, merge_bindings, read_bound
from frozen_runtime import select_archive, verify_for_run


def _member(run, native, release_path, release_digest, dependencies):
    final_path = run / 'submissions' / safe_id(native['submission_id']) / 'final.json'
    final, _ = read_bound(final_path, dependencies[rel(final_path)])
    if final['identity']['status'] != 'confirmed' or final['identity']['student_id'] != native['student_id']:
        raise ValueError('published member identity does not match final')
    return {'run': rel(run), 'submission_id': native['submission_id'],
            'release': rel(release_path), 'release_sha256': release_digest,
            'student_id': native['student_id'], 'source_path': final['source']['path'],
            'source_sha256': final['source']['sha256']}


def _base(directory, assignment_id):
    directory = resolve(directory)
    if not directory.is_relative_to(ROOT / 'output' / assignment_id) or directory.name.startswith('.'):
        raise ValueError('supplement base must be an explicit committed assignment delivery')
    aggregate = directory / 'delivery_provenance.json'
    if aggregate.is_file():
        proof, digest = read_bound(aggregate)
        if not proof.get('members'):
            raise ValueError('aggregate base lacks native member provenance; select a verified native delivery')
        files = {rel(directory / key): value for key, value in proof['files'].items()}
        verify_binding(files)
        verify_binding(proof['bindings'])
        return aggregate, digest, proof['members'], {**proof['bindings'], **files, rel(aggregate): digest}
    path = directory / 'release.json'
    release, digest = read_bound(path)
    plan = release['plan']
    run = resolve(plan['run'])
    if (release['state'] != 'local_delivery_checked' or plan['phase'] != 'production'
            or run.parent != ROOT / '批阅运行' / assignment_id
            or directory.parent != ROOT / 'output' / assignment_id / run.name / 'production'):
        raise ValueError('supplement base must be a committed production release for this assignment')
    dependencies = verify_for_run(run, plan['bindings'], root=ROOT)
    verify_binding(release['files'])
    members = [_member(run, native, path, digest, plan['bindings']) for native in plan['students']]
    merge_bindings(dependencies, {**release['files'], rel(path): digest})
    return path, digest, members, dependencies


def freeze_intake(run, snapshot, scope, config, grading, request):
    """Write inherited inputs inside init's staging directory and return intake hashes."""
    if scope['phase'] != 'production' or not scope['allow_grading'] or scope['selection']['kind'] != 'allowlist':
        raise ValueError('a supplement requires an authorized production grading scope')
    base, base_sha, members, protected = _base(request['base'], config['assignment_id'])
    base_ids = {m['submission_id']: m for m in members}
    base_students = {m['student_id'] for m in members}
    base_paths = {resolve(m['source_path']) for m in members}
    base_digests = {m['source_sha256'] for m in members}
    if not members or any(len(members) != len(values) for values in (base_ids, base_students, base_paths, base_digests)):
        raise ValueError('invalid effective membership in supplement base')
    base_runs = {resolve(m['run']) for m in members}
    if any(base_run.parent != run.parent for base_run in base_runs):
        raise ValueError('supplement base contains a different assignment')
    policy_run = resolve(request['policy_run']) if request.get('policy_run') else resolve(members[-1]['run'])
    if policy_run not in base_runs:
        raise ValueError('choose a policy run represented in the base delivery')
    scoring = aggregation.scoring_signature(config, grading)
    if any(aggregation.policy_signature(base_run) != scoring for base_run in base_runs):
        raise ValueError('supplement problem, scoring or completion requirements differ from base')
    if read(policy_run / 'snapshot/assignment.json')['rubric']['sha256'] != config['rubric']['sha256']:
        raise ValueError('supplement rubric differs from the selected base policy run')
    policy = capture_policy(policy_run, archived=select_archive(policy_run) is not None)
    merge_bindings(protected, policy['bindings'])
    policy_members = {m['submission_id'] for m in members if m['run'] == rel(policy_run)}
    if any(policy_members.intersection(case['affected_submission_ids']) for case in policy['pending']):
        raise ValueError('a published base submission has an unresolved policy case')

    selected = scope['selection']['files']
    input_hashes = {name: sha(resolve(name)) for name in selected}
    if (len(input_hashes) != len(set(input_hashes.values()))
            or any(resolve(name) in base_paths or digest in base_digests for name, digest in input_hashes.items())):
        raise ValueError('supplement repeats an existing source path or PDF digest')
    replacements = request.get('replacements', {})
    if not isinstance(replacements, dict) or set(replacements) - set(selected):
        raise ValueError('replacement must identify a selected new source path')
    if (not all(isinstance(sid, str) and sid in base_ids for sid in replacements.values())
            or len(set(replacements.values())) != len(replacements)):
        raise ValueError('replacement must identify one distinct, effective previous submission')

    patterns = []
    inherited_bindings = {}
    source_bindings = {}
    for pattern in policy['patterns']:
        if pattern['scope_kind'] != 'general':
            continue
        if any(pattern.get(key) is not True for key in ('generalization_authorized', 'anonymized', 'blind_safe')):
            raise ValueError('inherited general policy lacks authorization')
        fields = ('case_id', 'resolution_id', 'question_ids', 'scope_kind', 'applicability', 'outcome',
                  'deduction_units', 'paired_examples', 'generalization_authorized', 'anonymized', 'blind_safe')
        patterns.append({**{key: pattern[key] for key in fields}, 'affected_submission_ids': []})
        # Carry forward the source bundle on every generation of supplementation.
        original = pattern['bindings'] if 'bindings' in pattern else policy['global_bindings']
        candidate = policy_run / 'policy_cases' / pattern['case_id'] / 'resolutions' / (pattern['resolution_id'] + '.json')
        if rel(candidate) in policy['bindings']:
            original = {rel(candidate): policy['bindings'][rel(candidate)], **original}
        merge_bindings(source_bindings, original)
    for source, expected in sorted(source_bindings.items()):
        data = resolve(source).read_bytes()
        if hashlib.sha256(data).hexdigest() != expected or policy['bindings'].get(source) != expected:
            raise ValueError('inherited policy source changed: ' + source)
        relative = Path('inherited-policy-sources') / (expected + resolve(source).suffix.lower())
        write_bytes(snapshot / relative, data, immutable=True)
        inherited_bindings[rel(run / 'snapshot' / relative)] = expected
    verify_binding(protected)
    write_json(snapshot / 'inherited-general-policy.json', {'schema_version': '1.0',
               'kind': 'inherited_general_policy', 'source_run': rel(policy_run), 'patterns': patterns,
               'source_bindings': source_bindings, 'bindings': inherited_bindings}, immutable=True)
    write_json(snapshot / 'supplement.json', {'schema_version': '1.0', 'base_path': rel(base),
               'base_sha256': base_sha, 'base_members': members, 'new_sources': input_hashes,
               'replacements': replacements, 'authorization_note': scope['authorization_note']}, immutable=True)
    return input_hashes


def merge(run_path, transaction, *, write=False, policy_note=None, policy_evidence=()):
    """Build a new combined version from the pinned base and this native release."""
    run = resolve(run_path)
    frozen, _ = read_bound(run / 'snapshot_manifest.json')
    metadata = run / 'snapshot/supplement.json'
    intake, _ = read_bound(metadata, frozen['frozen_files'][rel(metadata)])
    base = resolve(intake['base_path'])
    if sha(base) != intake['base_sha256']:
        raise ValueError('pinned supplement base changed')
    aid = run.parent.name
    parent = ROOT / 'output' / aid / 'combined'
    target = resolve(parent / safe_id(transaction))
    if target.parent != parent:
        raise ValueError('combined version must be directly below the assignment combined directory')
    pointer_path = parent / 'current.json'
    if pointer_path.is_file():
        pointer = read(pointer_path)
        previous = resolve(pointer['directory']) / 'delivery_provenance.json'
        if previous.parent.parent != parent:
            raise ValueError('current combined pointer leaves the assignment combined directory')
        if sha(previous) != pointer['manifest_sha256']:
            raise ValueError('current combined delivery pointer is stale')
        if previous != base and previous != target / 'delivery_provenance.json':
            raise ValueError('combined delivery advanced; select the current base')

    native_root = ROOT / 'output' / aid / run.name / 'production'
    native_pointer = read(native_root / 'current.json')
    release_path = resolve(native_pointer['directory']) / 'release.json'
    release, release_hash = read_bound(release_path, native_pointer['release_sha256'])
    if release['plan']['run'] != rel(run) or release_path.parent.parent != native_root:
        raise ValueError('supplement release belongs to the wrong run')
    added = [_member(run, member, release_path, release_hash, release['plan']['bindings'])
             for member in release['plan']['students']]
    if {m['source_path']: m['source_sha256'] for m in added} != intake['new_sources'] or len(added) != len(intake['new_sources']):
        raise ValueError('native supplement release must include exactly the approved new sources')
    previous_members = {m['submission_id']: m for m in intake['base_members']}
    previous_students = {m['student_id'] for m in previous_members.values()}
    for member in added:
        replaces = intake['replacements'].get(member['source_path'])
        if replaces is not None:
            if previous_members[replaces]['student_id'] != member['student_id']:
                raise ValueError('replacement identity differs from the selected previous submission')
            del previous_members[replaces]
        elif member['student_id'] in previous_students:
            raise ValueError('supplement repeats a known student; authorize a specific replacement')
    selection = {'schema_version': '1.0', 'authorization_note': intake['authorization_note'],
                 'base_delivery': {'path': intake['base_path'], 'sha256': intake['base_sha256']},
                 'output_dir': rel(target), 'members': [
                     {key: member[key] for key in ('run', 'submission_id', 'release', 'release_sha256')}
                     for member in [*previous_members.values(), *added]]}
    if policy_note:
        selection.update(policy_equivalence_note=policy_note, policy_evidence_paths=list(policy_evidence))
    # Preflight uses the same selection and validation, without creating any
    # persistent files or advancing the version pointer.
    if not write:
        return aggregation.preflight_selection(selection)
    selection_path = run / 'supplement-aggregation' / (safe_id(transaction) + '.json')
    write_json(selection_path, selection, immutable=True)
    result = aggregation.aggregate(selection_path, write=True, resume=True)
    manifest_path = target / 'delivery_provenance.json'
    verify_binding({rel(base): intake['base_sha256']})
    write_json(pointer_path, {'transaction': transaction, 'directory': rel(target),
               'manifest_sha256': sha(manifest_path)})
    return {**result, 'pointer': rel(pointer_path), 'feedback_index': rel(target / 'index.md')}
