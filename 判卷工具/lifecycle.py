"""Bound, append-only lifecycle and scoring decisions.

Sidecars supplement v1 judgments. They never edit an initial/review or infer a
teacher reply. File bindings establish provenance, not the truth of a claim.
"""
from copy import deepcopy
from pathlib import Path
import hashlib
import json
import evidence
import records
from common import read, sha, rel, resolve, safe_id, write_bytes, write_json, verify_binding


BINDING_KEYS = ('assignment_id', 'run_id', 'submission_id', 'initial_record_sha256',
                'source_sha256', 'config_sha256', 'rubric_sha256')
EVENT_KINDS = {'identity_confirmed', 'review_invalidated', 'waiting_resolved',
               'uncertainty_resolved', 'reading_resolved'}


def need(value, message):
    if not value:
        raise records.ValidationError(message)


def nonempty(value, label):
    need(isinstance(value, str) and bool(value.strip()), label + ' must be nonempty')


def expected_binding(initial, ctx):
    data, digest, _ = records._read(initial)
    return {'assignment_id': data['assignment_id'], 'run_id': data['run_id'],
            'submission_id': data['submission_id'], 'initial_record_sha256': digest,
            'source_sha256': data['source']['sha256'], 'config_sha256': ctx.config_sha256,
            'rubric_sha256': data['rubric_sha256']}


def _base(entry, initial, ctx, *, adjustment=False):
    data = deepcopy(entry)
    identifier = 'adjustment_id' if adjustment else 'event_id'
    required = set(BINDING_KEYS) | {'schema_version', identifier, 'kind', 'actor_id',
        'authority', 'reason', 'payload', 'evidence_bindings', 'teacher_reply', 'supersedes'}
    need(set(data) - {'evidence_sources'} == required, 'invalid lifecycle fields')
    need(data['schema_version'] == '1.0', 'lifecycle version mismatch')
    safe_id(data[identifier])
    for key, value in expected_binding(initial, ctx).items():
        need(data[key] == value, 'lifecycle binding mismatch: ' + key)
    for key in ('actor_id', 'reason'):
        nonempty(data[key], key)
    need(data['authority'] in {'teacher', 'independent_reviewer', 'controller'}, 'unknown lifecycle authority')
    need(isinstance(data['payload'], dict), 'lifecycle payload must be an object')
    need(isinstance(data['evidence_bindings'], dict) and bool(data['evidence_bindings']),
         'lifecycle decision requires bound evidence')
    sources = data.get('evidence_sources', {})
    need(isinstance(sources, dict) and all(isinstance(source, str) and source
         and isinstance(path, str) and path in data['evidence_bindings'] and source != path
         for source, path in sources.items()), 'invalid lifecycle evidence sources')
    verify_binding(data['evidence_bindings'])
    if data['authority'] == 'teacher':
        teacher = data['teacher_reply']
        need(isinstance(teacher, dict) and set(teacher) == {'question_path', 'question_sha256', 'reply_path', 'reply_sha256'},
             'teacher decision requires actual question and original reply')
        for label in ('question', 'reply'):
            path, digest = teacher[label + '_path'], teacher[label + '_sha256']
            need(data['evidence_bindings'].get(path) == digest, 'teacher text not in evidence bindings')
            need(bool(resolve(path).read_text(encoding='utf-8-sig').strip()), 'teacher text must be nonempty')
    else:
        need(data['teacher_reply'] is None, 'nonteacher decision cannot claim teacher provenance')
    if data['supersedes'] is not None:
        safe_id(data['supersedes'])
        need(data['supersedes'] != data[identifier], 'lifecycle cannot supersede itself')
    need(data['kind'] == 'deduction_adjustment' if adjustment else data['kind'] in EVENT_KINDS,
         'unsupported lifecycle kind')
    return data


def _reference(value, fallback):
    return str(value) if isinstance(value, (str, Path)) else fallback


def _entries(values, initial, ctx, *, adjustment=False):
    identifier = 'adjustment_id' if adjustment else 'event_id'
    result, seen = [], set()
    for value in values or ():
        data = _base(records._read(value)[0], initial, ctx, adjustment=adjustment)
        need(data[identifier] not in seen, 'duplicate lifecycle ID')
        seen.add(data[identifier])
        result.append((data, _reference(value, identifier + ':' + data[identifier])))
    by_id = {d[identifier]: d for d, _ in result}
    need(all(d['supersedes'] is None or d['supersedes'] in by_id for d, _ in result),
         'superseded lifecycle ID missing')
    replaced = set()
    for data, _ in result:
        old = data['supersedes']
        if old is not None:
            need(old in by_id, 'superseded lifecycle ID missing')
            need(old not in replaced, 'conflicting replacement branches')
            need(by_id[old]['kind'] == data['kind'], 'replacement kind mismatch')
            if adjustment:
                need(by_id[old]['payload'].get('scope') == data['payload'].get('scope'), 'adjustment replacement scope mismatch')
            else:
                need(_event_target(by_id[old]) == _event_target(data), 'event replacement target mismatch')
            replaced.add(old)
        visited, cursor = set(), data
        while cursor['supersedes'] is not None:
            need(cursor[identifier] not in visited, 'lifecycle replacement cycle')
            visited.add(cursor[identifier])
            cursor = by_id[cursor['supersedes']]
    return [(d, ref) for d, ref in result if d[identifier] not in replaced]


def _event_target(event):
    payload = event['payload']
    return (event['kind'], payload.get('review_id'), payload.get('question_id'), payload.get('uncertainty_id'))


def _review_map(review_data):
    return {data['review_id']: (data, digest, path or data['review_id']) for data, digest, path in review_data}


def decisions(initial, reviews, ctx, events=(), adjustments=()):
    """Validate supplemental decisions and return deterministic replay controls."""
    data, _, _ = records._read(initial)
    review_data = [records._read(value) for value in reviews]
    revs = _review_map(review_data)
    active = _entries(events, initial, ctx)
    result = {'identity': None, 'invalid_reviews': set(), 'waiting': {}, 'uncertainties': {},
              'reading': {}, 'adjustments': [], 'references': []}
    qmap = {q['question_id']: q for q in data['questions']}
    seen_targets = set()
    for event, reference in active:
        kind, payload, actor = event['kind'], event['payload'], event['actor_id']
        target = _event_target(event)
        need(target not in seen_targets, 'conflicting active lifecycle targets; use explicit supersedes')
        seen_targets.add(target)
        result['references'].append(reference)
        qid = payload.get('question_id')
        if kind == 'identity_confirmed':
            need(set(payload) == {'identity'}, 'identity payload fields')
            identity = payload['identity']
            need(isinstance(identity, dict) and set(identity) == {'student_id', 'name', 'status'}, 'identity fields')
            need(identity['status'] == 'confirmed', 'identity event must explicitly confirm')
            nonempty(identity['student_id'], 'student ID'); nonempty(identity['name'], 'student name')
            need(event['authority'] in {'teacher', 'independent_reviewer'}, 'identity requires explicit confirming authority')
            if event['authority'] == 'independent_reviewer':
                need(actor != data['agent_id'] and actor != ctx.agent_id, 'identity cannot be self-confirmed by initial/controller')
            result['identity'] = deepcopy(identity)
        elif kind == 'review_invalidated':
            need(set(payload) == {'review_id', 'review_sha256'}, 'review invalidation payload fields')
            rid = payload['review_id']
            need(rid in revs and payload['review_sha256'] == revs[rid][1], 'invalidated review binding mismatch')
            need(event['authority'] in {'teacher', 'controller'} or actor == revs[rid][0]['reviewer_agent_id'],
                 'review invalidation requires controller, teacher or original reviewer')
            result['invalid_reviews'].add(rid)
        elif kind == 'waiting_resolved':
            need(set(payload) == {'review_id', 'review_sha256', 'question_id', 'waiting_only', 'finding_ids', 'confirming_review_ids'},
                 'waiting resolution payload fields')
            rid = payload['review_id']
            need(rid in revs and payload['review_sha256'] == revs[rid][1], 'waiting review binding mismatch')
            need(qid in qmap and payload['waiting_only'] is True, 'only an explicitly declared workflow wait may be closed')
            original = revs[rid][0]
            need(any(c['question_id'] == qid and c['decision'] == 'needs_human' for c in original['question_checks']),
                 'target is not an unresolved question check')
            need(event['authority'] == 'teacher' or
                 (event['authority'] == 'independent_reviewer' and actor == original['reviewer_agent_id']),
                 'only original waiting reviewer or teacher can classify and close that wait')
            need(isinstance(payload['finding_ids'], list) and bool(payload['finding_ids']), 'waiting closure must name awaited findings')
            need(isinstance(payload['confirming_review_ids'], list) and bool(payload['confirming_review_ids']), 'waiting closure needs independent confirmations')
            for fid in payload['finding_ids']:
                confirmations = []
                for confirming_id in payload['confirming_review_ids']:
                    need(confirming_id in revs and confirming_id != rid, 'unknown or self confirming review')
                    confirming = revs[confirming_id][0]
                    confirmations.extend(d['decision'] for d in confirming['finding_decisions'] if d['finding_id'] == fid)
                need(bool(confirmations) and len(set(confirmations)) == 1 and confirmations[0] in {'confirmed', 'rejected'},
                     'awaited finding lacks a closed independent confirmation')
            result['waiting'][(rid, qid)] = reference
        elif kind == 'uncertainty_resolved':
            need(set(payload) in ({'question_id', 'uncertainty_id'}, {'question_id', 'uncertainty_id', 'supersedes_ruling'}),
                 'uncertainty resolution payload fields')
            need(qid in qmap, 'unknown uncertainty question')
            uncertainty = next((u for u in qmap[qid]['uncertainties'] if u['uncertainty_id'] == payload['uncertainty_id']), None)
            need(uncertainty is not None, 'unknown uncertainty')
            need(event['authority'] == 'teacher' or
                 (event['authority'] == 'independent_reviewer' and actor not in {data['agent_id'], ctx.agent_id}),
                 'uncertainty needs independent or teacher authority')
            need(uncertainty['kind'] != 'policy' or event['authority'] == 'teacher', 'policy uncertainty requires an actual teacher reply')
            if event['authority'] != 'teacher':
                need(any(r['reviewer_agent_id'] == actor and qid in r['questions_reviewed'] for r, _, _ in review_data),
                     'independent resolution actor must have a bound review of that question')
            result['uncertainties'][(qid, uncertainty['uncertainty_id'])] = (
                event['reason'], reference, event['authority'], payload.get('supersedes_ruling'))
        elif kind == 'reading_resolved':
            need(set(payload) in ({'question_id'}, {'question_id', 'supersedes_ruling'}), 'reading resolution payload fields')
            need(qid in qmap and qmap[qid]['reading_state'] == 'uncertain', 'only an uncertain reading can be resolved as sufficient')
            need(event['authority'] == 'teacher' or
                 (event['authority'] == 'independent_reviewer' and actor not in {data['agent_id'], ctx.agent_id} and
                  any(r['reviewer_agent_id'] == actor and qid in r['questions_reviewed'] for r, _, _ in review_data)),
                 'reading resolution requires bound independent or teacher authority')
            result['reading'][qid] = (reference, event['authority'], payload.get('supersedes_ruling'))
    # An invalidated review may not supply evidence to close another wait.
    for event, _ in active:
        if event['kind'] == 'waiting_resolved':
            need(not (set(event['payload']['confirming_review_ids']) & result['invalid_reviews']),
                 'invalidated review cannot close a wait')
        if event['kind'] in {'uncertainty_resolved', 'reading_resolved'} and event['authority'] == 'independent_reviewer':
            qid = event['payload']['question_id']
            need(any(r['reviewer_agent_id'] == event['actor_id'] and qid in r['questions_reviewed']
                     and r['review_id'] not in result['invalid_reviews'] for r, _, _ in review_data),
                 'invalidated review cannot resolve uncertainty or reading')
    registry = records._registry(data, [r for r in review_data if r[0]['review_id'] not in result['invalid_reviews']])
    scopes = set()
    for adjustment, reference in _entries(adjustments, initial, ctx, adjustment=True):
        need(adjustment['authority'] == 'teacher', 'score adjustments require an actual teacher reply')
        payload = adjustment['payload']
        need(set(payload) == {'scope', 'units'}, 'adjustment payload fields')
        need(type(payload['units']) is int and payload['units'] >= 0, 'adjustment units must be a nonnegative integer')
        scope = payload['scope']
        need(isinstance(scope, dict) and set(scope) == {'kind', 'question_id', 'target_id'}, 'adjustment scope fields')
        qid, target = scope['question_id'], scope['target_id']
        need(qid in qmap and scope['kind'] in {'finding', 'root', 'question'}, 'unknown adjustment scope')
        if scope['kind'] == 'finding':
            need(target in registry and registry[target]['qid'] == qid, 'unknown adjustment finding')
        elif scope['kind'] == 'root':
            need(any(v['qid'] == qid and v['finding']['root_cause_id'] == target for v in registry.values()), 'unknown adjustment root')
        else:
            need(target == qid, 'question adjustment target must equal question ID')
            need(payload['units'] <= ctx.assignment['scoring']['question_rules'][qid]['max_units'], 'question adjustment exceeds cap')
        key = (scope['kind'], qid, target)
        need(key not in scopes, 'conflicting active score adjustments; use explicit supersedes')
        scopes.add(key)
        result['adjustments'].append((deepcopy(payload), reference, adjustment['reason']))
        result['references'].append(reference)
    return result


def _stored_paths(folder, *, adjustment=False, ignore=()):
    directory = resolve(Path(folder) / 'lifecycle' / ('adjustments' if adjustment else 'events'))
    suffix = '.adjustment.json' if adjustment else '.event.json'
    paths = set(directory.glob('*' + suffix))
    ignored = set(ignore)
    for commit in directory.glob('*.commit.json'):
        subject = commit.with_name(commit.name.removesuffix('.commit.json') + '.json')
        if subject not in ignored:
            need(subject.exists(), 'orphan lifecycle commit: subject missing')
            paths.add(subject)
    for catalog in (directory / 'catalog').glob('*.json'):
        entry = read(catalog)
        need(set(entry) == {'subject_path', 'subject_sha256'}, 'invalid lifecycle catalog')
        subject = resolve(entry['subject_path'])
        need(subject.parent == directory and subject.name.endswith(suffix), 'lifecycle catalog path mismatch')
        if subject not in ignored:
            need(subject.exists(), 'lifecycle catalog subject missing; recover the original input before retry')
            need(sha(subject) == entry['subject_sha256'], 'lifecycle catalog subject hash mismatch')
            paths.add(subject)
    return sorted(paths - ignored)


def event_paths(folder):
    return _stored_paths(folder)


def adjustment_paths(folder):
    return _stored_paths(folder, adjustment=True)


def catalog_path(path):
    entry = read(path)
    identifier = 'adjustment_id' if entry['kind'] == 'deduction_adjustment' else 'event_id'
    return path.parent / 'catalog' / (entry[identifier] + '.json')


def _verify_committed(path):
    commit = path.with_suffix('.commit.json')
    receipt = read(commit)
    verify_binding(receipt['bindings'])
    need(receipt['bindings'].get(rel(path)) == sha(path), 'lifecycle commit mismatch')
    entry = read(path)
    catalog = catalog_path(path)
    need(receipt['bindings'] == {rel(path): sha(path), rel(catalog): sha(catalog), **entry['evidence_bindings']},
         'lifecycle commit evidence mismatch')
    need(read(catalog) == {'subject_path': rel(path), 'subject_sha256': sha(path)}, 'lifecycle catalog mismatch')


def load_events(folder, initial, ctx, *, ignore=()):
    paths = _stored_paths(folder, ignore=ignore)
    for path in paths:
        _verify_committed(path)
        _base(read(path), initial, ctx)
    return paths


def load_adjustments(folder, initial, ctx, *, ignore=()):
    paths = _stored_paths(folder, adjustment=True, ignore=ignore)
    for path in paths:
        _verify_committed(path)
        _base(read(path), initial, ctx, adjustment=True)
    return paths


def dependencies(paths):
    result = []
    for path in paths:
        result.extend([path, path.with_suffix('.commit.json'), catalog_path(path)])
        result.extend(resolve(p) for p in read(path)['evidence_bindings'])
    return list(dict.fromkeys(result))


def active_review_paths(folder):
    folder = resolve(folder)
    paths = sorted((folder / 'reviews').glob('*.review.json'))
    events = event_paths(folder)
    if not events:
        return paths
    initial = folder / 'initial.json'
    run = folder.parent.parent
    ctx = records.load_config(run / 'snapshot/assignment.json', scope=run / 'run_scope.json', agent_id='controller')
    loaded = load_events(folder, initial, ctx)
    controls = decisions(initial, paths, ctx, loaded)
    return [p for p in paths if read(p)['review_id'] not in controls['invalid_reviews']]


def _bind_evidence(value, draft, run, question, reply):
    bindings, sources = evidence.capture_bindings(run, draft.get('evidence_bindings', {}))
    if value.get('authority') == 'teacher':
        need(question is not None and reply is not None, 'teacher action requires question and original reply paths')
        asserted = draft.get('teacher_reply')
        if 'teacher_reply' in draft:
            need(isinstance(asserted, dict) and set(asserted) ==
                 {'question_path', 'question_sha256', 'reply_path', 'reply_sha256'}, 'draft teacher provenance mismatch')
        original, provenance = {}, {}
        for label, supplied in (('question', question), ('reply', reply)):
            source = rel(resolve(supplied))
            captured = sources.get(source, source)
            if captured not in bindings:
                expected = asserted[label + '_sha256'] if asserted else None
                snapshot = evidence.capture(run, source, expected)
                captured = snapshot['path']
                bindings[captured] = snapshot['sha256']
                if source != captured:
                    sources[source] = captured
            original[label + '_path'] = source
            provenance[label + '_path'] = captured
            original[label + '_sha256'] = provenance[label + '_sha256'] = bindings[captured]
        if asserted is not None:
            need(asserted in (original, provenance), 'draft teacher provenance mismatch')
        value['teacher_reply'] = provenance
    else:
        need(question is None and reply is None, 'nonteacher action cannot attach a teacher reply')
        need(draft.get('teacher_reply') is None, 'nonteacher draft cannot claim teacher provenance')
        value['teacher_reply'] = None
    value['evidence_bindings'] = bindings
    value['evidence_sources'] = sources


def _bind_legacy_evidence(value, draft, question, reply):
    """Reconstruct historical records only when retrying their exact input."""
    value.setdefault('evidence_bindings', {})
    if value.get('authority') == 'teacher':
        need(question is not None and reply is not None, 'teacher action requires question and original reply paths')
        qp, rp = resolve(question), resolve(reply)
        provenance = {'question_path': rel(qp), 'question_sha256': sha(qp), 'reply_path': rel(rp), 'reply_sha256': sha(rp)}
        if 'teacher_reply' in draft:
            need(draft['teacher_reply'] == provenance, 'draft teacher provenance mismatch')
        value['teacher_reply'] = provenance
        annotations = {rel(qp): provenance['question_sha256'], rel(rp): provenance['reply_sha256']}
        need(all(p not in value['evidence_bindings'] or value['evidence_bindings'][p] == h
                 for p, h in annotations.items()), 'draft evidence SHA-256 mismatch')
        value['evidence_bindings'] = {**value['evidence_bindings'], **annotations}
    else:
        need(question is None and reply is None, 'nonteacher action cannot attach a teacher reply')
        need(draft.get('teacher_reply') is None, 'nonteacher draft cannot claim teacher provenance')
        value['teacher_reply'] = None


def _record(job_path, record_path, question=None, reply=None, *, adjustment=False):
    import runfiles
    job, run, ctx = runfiles.load_job(job_path)
    folder = resolve(job['output_dir'])
    initial = folder / 'initial.json'
    runfiles.verify_commit(initial)
    draft = read(resolve(record_path))
    identifier = 'adjustment_id' if adjustment else 'event_id'
    safe_id(draft.get(identifier))
    need(draft.get('schema_version', '1.0') == '1.0', 'lifecycle draft version mismatch')
    need('evidence_sources' not in draft, 'lifecycle evidence sources are recorded by the tool')
    value = {**draft, 'schema_version': '1.0', **expected_binding(initial, ctx)}
    for key in BINDING_KEYS:
        if key in draft:
            need(draft[key] == value[key], 'draft lifecycle binding mismatch: ' + key)
    value.setdefault('supersedes', None)
    leaf = value[identifier] + ('.adjustment.json' if adjustment else '.event.json')
    target = folder / 'lifecycle' / ('adjustments' if adjustment else 'events') / leaf
    existing = read(target) if target.exists() else None
    if existing is not None and 'evidence_sources' not in existing:
        _bind_legacy_evidence(value, draft, question, reply)
    else:
        _bind_evidence(value, draft, run, question, reply)
    value = _base(value, initial, ctx, adjustment=adjustment)
    if existing is not None:
        need(existing == value, 'immutable lifecycle retry must use the same content')
        value = existing
    events = load_events(folder, initial, ctx, ignore=[target])
    adjustments = load_adjustments(folder, initial, ctx, ignore=[target])
    if adjustment:
        adjustments.append(value)
    else:
        events.append(value)
    all_reviews = sorted((folder / 'reviews').glob('*.review.json'))
    decisions(initial, all_reviews, ctx, events, adjustments)
    payload = (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False,
                          sort_keys=existing is None and 'evidence_sources' in value) + '\n').encode('utf-8')
    catalog = target.parent / 'catalog' / (value[identifier] + '.json')
    write_json(catalog, {'subject_path': rel(target), 'subject_sha256': hashlib.sha256(payload).hexdigest()}, immutable=True)
    write_bytes(target, payload, immutable=True)
    commit = target.with_suffix('.commit.json')
    write_json(commit, {'bindings': {rel(target): sha(target), rel(catalog): sha(catalog), **value['evidence_bindings']}}, immutable=True)
    return {'submission_id': folder.name, 'state': 'recorded; finalize and regenerate affected output', 'path': rel(target)}


def record_event(job_path, record_path, question=None, reply=None):
    return _record(job_path, record_path, question, reply)


def record_adjustment(job_path, record_path, question=None, reply=None):
    return _record(job_path, record_path, question, reply, adjustment=True)
