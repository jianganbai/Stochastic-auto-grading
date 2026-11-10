"""Bound policy questions, teaching patterns and continuous improvement notes.

These append-only sidecars do not invent teacher replies or change mathematical
findings. Pending cases are consumed by runfiles' confirmation gate. New policy
patterns supplement frozen requirements; they never rewrite their snapshot.
"""
from copy import deepcopy
import hashlib
import json
from pathlib import Path

from common import read, sha, rel, resolve, safe_id, binding, verify_binding, write_json


def _load_run(path):
    from runfiles import load_run
    return load_run(path)


def _load_job(path):
    from runfiles import load_job
    return load_job(path)


def _record(value):
    return read(resolve(value)) if isinstance(value, (str, Path)) else deepcopy(value)


def _text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(label + ' must be nonempty text')
    return value


def _texts(value, label, *, minimum=0):
    if not isinstance(value, list) or len(value) < minimum or any(not isinstance(x, str) or not x.strip() for x in value):
        raise ValueError(label + ' must be a list of nonempty text')
    if len(value) != len(set(value)):
        raise ValueError(label + ' contains duplicates')
    return value


def _fields(record, required, optional=()):
    if not isinstance(record, dict) or set(required) - set(record) or set(record) - set(required) - set(optional):
        raise ValueError('invalid record fields; required: ' + ', '.join(sorted(required)))


def _write(path, value):
    # Canonical key order makes retries independent of JSON object key ordering.
    write_json(path, json.loads(json.dumps(value, sort_keys=True, ensure_ascii=False)), immutable=True)


def _value_sha(value):
    return hashlib.sha256((json.dumps(value, sort_keys=True, ensure_ascii=False, indent=2,
                          allow_nan=False) + '\n').encode('utf-8')).hexdigest()


def _run_bindings(run, entries, submission_ids=()):
    paths = [run / 'snapshot_manifest.json', run / 'run_scope.json',
             run / 'snapshot/assignment.json', run / 'snapshot/grading_spec.json']
    by_id = {e['submission_id']: e for e in entries}
    if not set(submission_ids) <= set(by_id):
        raise ValueError('unknown affected submission')
    for sid in submission_ids:
        entry = by_id[sid]
        folder = resolve(entry['output_dir'])
        if folder != run / 'submissions' / safe_id(sid):
            raise ValueError('affected submission directory mismatch')
        source = resolve(entry['source_path'])
        if sha(source) != entry['source_sha256']:
            raise ValueError('affected source changed')
        paths += [folder / 'job.json', folder / 'source.json', source]
    return binding(paths)


def _frame(run, ctx, kind):
    return {'schema_version': '1.0', 'kind': kind,
            'assignment_id': ctx.assignment['assignment_id'], 'run_id': run.name,
            'config_sha256': ctx.config_sha256,
            'grading_spec_sha256': sha(run / 'snapshot/grading_spec.json')}


def _verify_frame(record, run, ctx, kind):
    for key, expected in _frame(run, ctx, kind).items():
        if record.get(key) != expected:
            raise ValueError('stewardship binding mismatch: ' + key)
    verify_binding(record.get('bindings', {}))


def _case_input(record, ctx, entries):
    required = {'case_id', 'author_id', 'question_ids', 'affected_submission_ids',
                'context', 'question', 'options', 'evidence_paths'}
    _fields(record, required)
    safe_id(record['case_id'])
    for key in ('author_id', 'context', 'question'):
        _text(record[key], key)
    _texts(record['question_ids'], 'question_ids', minimum=1)
    _texts(record['affected_submission_ids'], 'affected_submission_ids', minimum=1)
    if not set(record['question_ids']) <= set(ctx.assignment['question_ids']):
        raise ValueError('policy question outside frozen question scope')
    if not set(record['affected_submission_ids']) <= {e['submission_id'] for e in entries}:
        raise ValueError('unknown affected submission')
    _texts(record['options'], 'options', minimum=2)
    _texts(record['evidence_paths'], 'evidence_paths')
    record['evidence_paths'] = [rel(resolve(p)) for p in record['evidence_paths']]
    return record


def open_policy_case(run_path, record):
    """Persist a concrete unanswered question immediately; do not send it."""
    run, ctx, entries = _load_run(run_path)
    record = _case_input(_record(record), ctx, entries)
    paths = [resolve(p) for p in record['evidence_paths']]
    bindings = _run_bindings(run, entries, record['affected_submission_ids'])
    bindings.update(binding(paths))
    value = {**_frame(run, ctx, 'policy_case'), **record, 'state': 'pending',
             'bindings': bindings}
    path = run / 'policy_cases' / record['case_id'] / 'case.json'
    # Install the registration first: an interrupted case write must be visible
    # as an incomplete gate, never silently treated as no pending question.
    registration = run / 'policy_cases/catalog' / (record['case_id'] + '.json')
    _write(registration, {'case_id': record['case_id'], 'case_path': rel(path),
                          'case_sha256': _value_sha(value)})
    _write(path, value)
    return {'case_id': record['case_id'], 'state': 'pending', 'path': rel(path),
            'question': record['question'], 'external_messages_sent': 0}


def _read_case(path, run, ctx, entries):
    data = read(path)
    _verify_frame(data, run, ctx, 'policy_case')
    fields = {k: data[k] for k in ('case_id', 'author_id', 'question_ids',
              'affected_submission_ids', 'context', 'question', 'options', 'evidence_paths')}
    _case_input(fields, ctx, entries)
    if path != run / 'policy_cases' / safe_id(data['case_id']) / 'case.json' or data.get('state') != 'pending':
        raise ValueError('policy case path/state mismatch')
    registration = read(run / 'policy_cases/catalog' / (data['case_id'] + '.json'))
    if registration != {'case_id': data['case_id'], 'case_path': rel(path), 'case_sha256': sha(path)}:
        raise ValueError('policy case registration mismatch')
    expected = _run_bindings(run, entries, data['affected_submission_ids'])
    expected.update(binding([resolve(p) for p in data['evidence_paths']]))
    if data['bindings'] != expected:
        raise ValueError('policy case evidence set mismatch')
    return data


def _resolution_input(record):
    required = {'resolution_id', 'case_id', 'author_id', 'scope_kind', 'applicability',
                'outcome', 'deduction_units', 'paired_examples', 'supersedes'}
    optional = {'generalization_authorized', 'anonymized', 'blind_safe'}
    _fields(record, required, optional)
    safe_id(record['resolution_id']); safe_id(record['case_id'])
    for key in ('author_id', 'applicability', 'outcome'):
        _text(record[key], key)
    if record['scope_kind'] not in {'case', 'general'}:
        raise ValueError('scope_kind must be case or general')
    if type(record['deduction_units']) is not int or record['deduction_units'] < 0:
        raise ValueError('deduction_units must be a nonnegative integer')
    if record['supersedes'] is not None:
        safe_id(record['supersedes'])
    paired = record['paired_examples']
    if not isinstance(paired, dict) or set(paired) != {'deduct', 'no_deduct'}:
        raise ValueError('paired_examples needs deduct and no_deduct cases')
    for name, example in paired.items():
        _fields(example, {'facts', 'reason', 'deduction_units'})
        _text(example['facts'], 'paired facts'); _text(example['reason'], 'paired reason')
        if type(example['deduction_units']) is not int or example['deduction_units'] < 0:
            raise ValueError('paired example units must be nonnegative integers')
        if (name == 'no_deduct') != (example['deduction_units'] == 0):
            raise ValueError('paired example deduction label/units disagree')
    if record['scope_kind'] == 'general' and not all(record.get(k) is True for k in
            ('generalization_authorized', 'anonymized', 'blind_safe')):
        raise ValueError('general policy requires explicit authorization and anonymized blind-safe examples')
    return record


def _chain(records, id_field):
    if not records:
        return None
    ids = {r[id_field] for r in records}
    if len(ids) != len(records):
        raise ValueError('duplicate event ID')
    previous = [r['supersedes'] for r in records if r['supersedes'] is not None]
    if not set(previous) <= ids or len(previous) != len(set(previous)):
        raise ValueError('replacement chain references unknown event or branches')
    roots = [r for r in records if r['supersedes'] is None]
    tips = [r for r in records if r[id_field] not in previous]
    if len(roots) != 1 or len(tips) != 1:
        raise ValueError('replacement chain must have one root and tip')
    by_id = {r[id_field]: r for r in records}
    visited, current = set(), tips[0]
    while current is not None:
        cid = current[id_field]
        if cid in visited:
            raise ValueError('replacement cycle')
        visited.add(cid)
        current = by_id.get(current['supersedes'])
    if visited != ids:
        raise ValueError('disconnected replacement chain')
    return tips[0]


def _case_bundle(path, run, ctx, entries):
    case = _read_case(path, run, ctx, entries)
    dependencies = [path, run / 'policy_cases/catalog' / (case['case_id'] + '.json')]
    dependencies += [resolve(p) for p in case['bindings']]
    resolutions = []
    for rp in sorted((path.parent / 'resolutions').glob('*.json')):
        data = read(rp)
        _verify_frame(data, run, ctx, 'policy_resolution')
        source = {k: data[k] for k in ('resolution_id', 'case_id', 'author_id', 'scope_kind',
                  'applicability', 'outcome', 'deduction_units', 'paired_examples', 'supersedes')}
        source.update({k: data[k] for k in ('generalization_authorized', 'anonymized', 'blind_safe') if k in data})
        _resolution_input(source)
        if data['case_id'] != case['case_id'] or rp.name != data['resolution_id'] + '.json':
            raise ValueError('policy resolution target/path mismatch')
        if data.get('authority') != 'teacher' or data.get('case_sha256') != sha(path):
            raise ValueError('policy resolution lacks the bound case and teacher authority')
        question, reply = resolve(data['question_path']), resolve(data['reply_path'])
        if question.read_text(encoding='utf-8-sig').strip() != case['question'].strip():
            raise ValueError('stored teacher question does not match the opened case')
        _text(reply.read_text(encoding='utf-8-sig'), 'actual teacher reply')
        expected = {rel(path): sha(path), rel(question): sha(question), rel(reply): sha(reply)}
        if data['bindings'] != expected:
            raise ValueError('policy reply evidence set mismatch')
        resolutions.append(data)
        dependencies += [rp, question, reply]
    return case, _chain(resolutions, 'resolution_id'), list(dict.fromkeys(dependencies))


def resolve_policy_case(run_path, record, question_path, reply_path):
    """Bind an actual human answer and append a scoped, paired teaching pattern."""
    run, ctx, entries = _load_run(run_path)
    record = _resolution_input(_record(record))
    case_path = run / 'policy_cases' / record['case_id'] / 'case.json'
    case, latest, _ = _case_bundle(case_path, run, ctx, entries)
    question, reply = resolve(question_path), resolve(reply_path)
    if question.read_text(encoding='utf-8-sig').strip() != case['question'].strip():
        raise ValueError('actual question must match opened policy case')
    _text(reply.read_text(encoding='utf-8-sig'), 'actual teacher reply')
    value = {**_frame(run, ctx, 'policy_resolution'), **record, 'authority': 'teacher',
             'case_sha256': sha(case_path), 'question_path': rel(question), 'reply_path': rel(reply),
             'bindings': binding([case_path, question, reply])}
    path = case_path.parent / 'resolutions' / (record['resolution_id'] + '.json')
    if not path.exists() and record['supersedes'] != (latest['resolution_id'] if latest else None):
        raise ValueError('resolution must explicitly supersede the current version')
    _write(path, value)
    _case_bundle(case_path, run, ctx, entries)
    return {'case_id': record['case_id'], 'resolution_id': record['resolution_id'],
            'state': 'resolved', 'scope_kind': record['scope_kind'], 'path': rel(path),
            'limits': 'Pattern records do not themselves confirm findings or apply deductions.'}


def policy_state(run_path, submission_id=None):
    """Return verified pending gates, effective patterns and their dependencies."""
    run, ctx, entries = _load_run(run_path)
    if submission_id is not None and submission_id not in {e['submission_id'] for e in entries}:
        raise ValueError('unknown policy subject')
    pending, patterns, dependencies = [], [], []
    registered = []
    for registration_path in sorted((run / 'policy_cases/catalog').glob('*.json')):
        registration = read(registration_path)
        safe_id(registration.get('case_id'))
        expected_path = run / 'policy_cases' / registration['case_id'] / 'case.json'
        if registration_path.name != registration['case_id'] + '.json' or registration.get('case_path') != rel(expected_path):
            raise ValueError('policy case registration path mismatch')
        registered.append(expected_path)
    actual = set((run / 'policy_cases').glob('*/case.json'))
    if set(registered) != actual:
        raise ValueError('policy case registration incomplete; recover the original case/registration')
    for path in registered:
        case, latest, deps = _case_bundle(path, run, ctx, entries)
        affected = submission_id is None or submission_id in case['affected_submission_ids']
        # Every registered case is validated above. Only applicable cases enter
        # this subject's mathematical dependencies: an unrelated pending case
        # must not invalidate somebody else's already confirmed score. A later
        # explicitly general resolution becomes applicable to all subjects.
        if affected or (latest is not None and latest['scope_kind'] == 'general'):
            dependencies += deps
        if latest is None:
            if affected:
                pending.append(case)
        elif latest['scope_kind'] == 'general' or affected:
            patterns.append({**latest, 'question_ids': case['question_ids'],
                             'affected_submission_ids': case['affected_submission_ids']})
    return {'pending': pending, 'patterns': patterns,
            'dependencies': list(dict.fromkeys(dependencies))}


def record_improvement(run_path, record):
    """Persist an observation or its follow-up now, with evidence and context."""
    run, ctx, entries = _load_run(run_path)
    record = _record(record)
    required = {'improvement_id', 'event_id', 'author_id', 'stage', 'summary', 'context',
                'steps', 'expected', 'actual', 'impact', 'workaround', 'suggestion',
                'status', 'evidence_paths', 'supersedes'}
    _fields(record, required, {'public_case'})
    safe_id(record['improvement_id']); safe_id(record['event_id'])
    for key in ('author_id', 'stage', 'summary', 'context', 'expected', 'actual',
                'impact', 'workaround', 'suggestion'):
        _text(record[key], key)
    _texts(record['steps'], 'steps', minimum=1)
    _texts(record['evidence_paths'], 'evidence_paths')
    if record['status'] not in {'open', 'investigating', 'resolved', 'deferred', 'rejected'}:
        raise ValueError('unknown improvement status')
    if record['supersedes'] is not None:
        safe_id(record['supersedes'])
    record['evidence_paths'] = [rel(resolve(p)) for p in record['evidence_paths']]
    if 'public_case' in record:
        public = record['public_case']
        _fields(public, {'title', 'context', 'steps', 'expected', 'actual', 'suggestion', 'anonymized'})
        if public['anonymized'] is not True:
            raise ValueError('public example requires explicit anonymization declaration')
        for key in ('title', 'context', 'expected', 'actual', 'suggestion'):
            _text(public[key], 'public ' + key)
        _texts(public['steps'], 'public steps', minimum=1)
    value = {**_frame(run, ctx, 'improvement_event'), **record,
             'bindings': {**_run_bindings(run, entries),
                          **binding([resolve(p) for p in record['evidence_paths']])}}
    directory = run / 'improvements' / record['improvement_id'] / 'events'
    prior = []
    for path in sorted(directory.glob('*.json')):
        old = read(path)
        _verify_frame(old, run, ctx, 'improvement_event')
        prior.append(old)
    latest = _chain(prior, 'event_id')
    path = directory / (record['event_id'] + '.json')
    if not path.exists() and record['supersedes'] != (latest['event_id'] if latest else None):
        raise ValueError('improvement follow-up must supersede its current version')
    _write(path, value)
    _chain(prior + ([] if path in [directory / (r['event_id'] + '.json') for r in prior] else [value]), 'event_id')
    public_path = None
    if 'public_case' in record:
        public_path = run / 'improvements/public' / record['improvement_id'] / (record['event_id'] + '.json')
        _write(public_path, {'schema_version': '1.0', 'source_kind': 'anonymized_observation',
                            'source_event_sha256': sha(path), **record['public_case']})
    return {'improvement_id': record['improvement_id'], 'event_id': record['event_id'],
            'status': record['status'], 'path': rel(path),
            'public_case_path': rel(public_path) if public_path else None,
            'limits': 'The author must verify anonymization; byte hashes cannot prove it.'}


def _role_instructions(path, role):
    text = path.read_text(encoding='utf-8-sig')
    heading = '## 单份初判' if role == 'initial' else '## 独立复核（两次交付）'
    if heading not in text:
        raise ValueError('frozen role instructions do not contain requested role')
    return text.split(heading, 1)[1].split('\n## ', 1)[0].strip()


def build_worker_packet(job_path, role):
    """Build a source-bound initial/blind packet without prior grading content."""
    if role == 'review':
        role = 'blind_review'
    if role not in {'initial', 'blind_review'}:
        raise ValueError('worker packet role must be initial or blind_review')
    job, run, ctx = _load_job(job_path)
    job_path = resolve(job_path)
    folder = resolve(job['output_dir'])
    spec_path = run / 'snapshot/grading_spec.json'
    spec = read(spec_path)
    role_path = resolve(job['role_spec_path'])
    prepared_path = folder / 'pages/prepared.json'
    prepared = read(prepared_path)
    verify_binding(prepared['files'])
    images = [folder / 'pages' / f'page-{n:04}.png' for n in range(1, job['page_count'] + 1)]
    canonical = {rel(p.with_suffix(suffix)) for p in images for suffix in ('.png', '.txt', '.json')}
    if not set(prepared['files']) <= canonical:
        raise ValueError('source page manifest includes non-source or noncanonical files')
    if not all(rel(p) in prepared['files'] for p in images):
        raise ValueError('canonical source page manifest is incomplete')
    state = policy_state(run, job['submission_id'])
    general = [{k: p[k] for k in ('case_id', 'resolution_id', 'question_ids', 'applicability',
               'outcome', 'deduction_units', 'paired_examples')} for p in state['patterns']
               if p['scope_kind'] == 'general' and p.get('anonymized') is True and p.get('blind_safe') is True]
    # Cases are intentionally not copied here: their observations or decisions
    # can reveal the subject's prior grading. The controller opens them only in
    # the comparison phase after sealed independent observations are saved.
    paths = [job_path, run / 'snapshot_manifest.json', run / 'run_scope.json',
             run / 'snapshot/assignment.json', spec_path, role_path, prepared_path]
    paths += [resolve(p) for p in prepared['files']] + state['dependencies']
    paths += [resolve(job['problem_path']), resolve(job['source']['path'])]
    manifest = read(run / 'snapshot_manifest.json')
    materials = [{'path': m['snapshot_path'], 'sha256': m['sha256']} for m in manifest.get('materials', [])
                 if m['snapshot_path'] == job['problem_path'] or str(m['original_path']).endswith('.tex')]
    paths += [resolve(m['path']) for m in materials]
    value = {'schema_version': '1.0', 'kind': 'worker_packet', 'role': role,
             'submission_id': job['submission_id'], 'job_path': rel(job_path),
             'source': job['source'], 'source_pages': [rel(p) for p in images],
             'problem_materials': materials, 'requirements': spec['requirements'],
             'deduction_rules': spec['deduction_rules'], 'scoring': ctx.assignment['scoring'],
             'role_instructions': _role_instructions(role_path, role),
             'general_patterns': general,
             'pending_policy_gates': [{'case_id': c['case_id'], 'question_ids': c['question_ids']}
                                      for c in state['pending']],
             'bindings': binding(list(dict.fromkeys(paths))),
             'limits': 'No initial, review result, final score or feedback is included. '
                       'Hash verification reads bytes; do not open private case observations before blind notes are sealed.'}
    digest = hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode('utf-8')).hexdigest()
    path = run / 'worker_packets' / job['submission_id'] / role / (digest + '.json')
    _write(path, value)
    current = path.parent / 'current.json'
    write_json(current, {'packet_path': rel(path), 'packet_sha256': sha(path)})
    return {'packet': rel(path), 'sha256': sha(path), 'role': role,
            'general_patterns': len(general), 'pending_policy_gates': len(state['pending'])}
