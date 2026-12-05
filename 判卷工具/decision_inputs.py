"""Canonical membership and captured hashes for formal decision inputs."""
import hashlib
import json

from common import binding, rel, verify_binding


_REVIEW_SUFFIXES = ('.review.json', '.review.audit.json', '.review.commit.json',
                    '.review.intent.json', '.notes.json', '.notes.receipt.json', '.supplemental.json')
_REVIEW_DECISIONS = ('.review.json', '.supplemental.json')
_ATTACHED_REVIEW_SUFFIXES = ('.review.audit.json', '.review.commit.json', '.review.intent.json', '.supplemental.json')


def _members(directory, patterns):
    return tuple(sorted({path for pattern in patterns for path in directory.glob(pattern)}))


def policy_members(run):
    """Include protocol artifacts even when their registration is malformed or missing."""
    cases = _members(run / 'policy_cases', ('catalog/*.json', '*/case.json', '*/resolutions/*.json'))
    baseline = _members(run / 'snapshot', ('inherited-general-policy.json',))
    return tuple(sorted(cases + baseline))


def lifecycle_members(folder):
    lifecycle = folder / 'lifecycle'
    return _members(lifecycle, ('events/*.event.json', 'adjustments/*.adjustment.json',
                                'events/catalog/*.json', 'adjustments/catalog/*.json',
                                'events/*.commit.json', 'adjustments/*.commit.json'))


def review_members(folder):
    return _members(folder / 'reviews', ('*' + suffix for suffix in _REVIEW_SUFFIXES))


def review_bundle_members(folder, review_id):
    return _members(folder / 'reviews', (review_id + suffix for suffix in _REVIEW_SUFFIXES))


def check_review_subjects(folder):
    members = review_members(folder)
    review_ids = {path.name.removesuffix('.review.json') for path in members if path.name.endswith('.review.json')}
    for path in members:
        for suffix in _ATTACHED_REVIEW_SUFFIXES:
            if path.name.endswith(suffix) and path.name.removesuffix(suffix) not in review_ids:
                raise ValueError('orphan review stage sidecar: ' + path.name)


def modern_subject_members(folder):
    return (*lifecycle_members(folder), *_members(folder / 'reviews', ('*.supplemental.json',)))


def subject_decision_members(folder):
    """Formal additions which every current final must cover, including orphans."""
    return tuple(sorted({*modern_subject_members(folder),
                         *_members(folder, ('teacher_rulings.json', 'teacher_rulings.provenance.json')),
                         *(path for path in review_members(folder) if path.name.endswith(_REVIEW_DECISIONS))}))


def subject_members(folder):
    """Formal decision membership plus review evidence and in-flight acceptance."""
    return tuple(sorted(set(subject_decision_members(folder)) | set(review_members(folder))))


def run_members(run):
    return tuple(sorted({*policy_members(run),
                         *(path for folder in (run / 'submissions').glob('*') for path in subject_members(folder))}))


def merge_bindings(target, observed):
    """Preserve the expected digest when two validated views overlap."""
    for path, digest in observed.items():
        if path in target and target[path] != digest:
            raise ValueError('dependency changed: ' + path)
        target[path] = digest


def read_bound(path, expected=None):
    """Decode the same bytes whose digest is captured or required."""
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if expected is not None and digest != expected:
        raise ValueError('dependency changed: ' + rel(path))
    return json.loads(raw.decode('utf-8-sig')), digest


def capture_policy(run, *, archived=False):
    members = policy_members(run)
    if not members:
        return {'pending': [], 'patterns': [], 'bindings': {}, 'case_bindings': {}}
    before = binding(members)
    if archived:
        from frozen_runtime import query
        state = query(run, 'policy-status')
    else:
        from stewardship import policy_state
        state = policy_state(run)
    if set(before) - set(state['bindings']):
        raise ValueError('orphan or unregistered policy decision artifact')
    merge_bindings(before, state['bindings'])
    verify_binding(before)
    if policy_members(run) != members:
        raise ValueError('policy case input set changed during validation')
    return state


def subject_policy_bindings(run, sid, state):
    """Return all evidence from the verified applicable case bundles."""
    selected = {c['case_id'] for c in state['pending'] + state['patterns']
                if c.get('scope_kind') == 'general' or sid in c['affected_submission_ids']}
    result = dict(state.get('global_bindings', {}))
    if 'case_bindings' in state:
        for case_id in sorted(selected):
            merge_bindings(result, state['case_bindings'][case_id])
        return result
    # Older policy-status reports provide a flat verified binding map. Use the
    # exact archived report's hashes while recovering each case's evidence set.
    bindings = state['bindings']
    formal = {path for path in policy_members(run) if rel(path) in bindings}
    for case_id in sorted(selected):
        case_dir = run / 'policy_cases' / case_id
        registration = run / 'policy_cases/catalog' / (case_id + '.json')
        for path in sorted(p for p in formal if p == registration or p.is_relative_to(case_dir)):
            name = rel(path)
            result[name] = bindings[name]
            if path != registration:
                data, _ = read_bound(path, bindings[name])
                for evidence, digest in data['bindings'].items():
                    if bindings.get(evidence) != digest:
                        raise ValueError('archived policy evidence mismatch: ' + evidence)
                    merge_bindings(result, {evidence: digest})
    return result


def require_covered(ledger, decisions):
    if any(ledger.get(path) != expected for path, expected in decisions.items()):
        raise ValueError('new decision sidecar is not covered by the current final dependencies')
