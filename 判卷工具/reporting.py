"""Deterministic fact, deduction and question reports; never assign grades."""
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
import csv
import hashlib
import io
import json
import os
import common

from common import binding, read, sha, rel, resolve, write_json, write_bytes, verify_binding
from decision_inputs import (capture_policy, lifecycle_members, merge_bindings, policy_members,
                             read_bound, require_covered, review_members, run_members,
                             subject_decision_members, subject_policy_bindings)


DETAIL_FIELDS = ['submission_id', 'student_id', 'name', 'question_id', 'finding_id', 'root_cause_id',
                 'kind', 'description', 'impact', 'correction', 'correct_math',
                 'original_description', 'original_impact', 'original_correction',
                 'proposed_units', 'applied_units', 'proposed_points', 'applied_points',
                 'applied_reason', 'review_state', 'region_ids', 'source_path', 'effective_run_id']
STAT_FIELDS = ['question_id', 'confirmed_submissions', 'submissions_with_errors',
               'submissions_with_deductions', 'missing_questions', 'error_occurrences',
               'causal_roots', 'positive_candidate_roots', 'applied_units', 'applied_points']
SUMMARY_FIELDS = ['submission_id', 'student_id', 'name', 'state', 'confirmed_score', 'source_path']
PENDING_FIELDS = ['submission_id', 'state', 'details']
EXPORT_NAMES = ('summary.csv', 'needs_human.csv', 'findings_detail.csv', 'question_statistics.csv')


def detail_tables(items, assignment):
    """items are (current final mapping, optional current display plan)."""
    unit = Decimal(assignment['scoring']['unit_value'])
    stats = {qid: dict.fromkeys(STAT_FIELDS[1:-1], 0) for qid in assignment['question_ids']}
    details = []
    seen = set()
    for final, plan in items:
        sid = final['submission_id']
        if sid in seen:
            raise ValueError('duplicate effective submission in report')
        seen.add(sid)
        if final['release']['state'] not in {'ready', 'final'}:
            raise ValueError('only closed final records enter deduction statistics')
        total = 0
        for q in final['questions']:
            qid = q['question_id']
            visible = [f for f in q['findings'] if f['review_state'] == 'confirmed']
            if sum(f['applied_units'] for f in visible) != q['final_units']:
                raise ValueError('finding/question deduction sum mismatch')
            stat = stats[qid]
            stat['confirmed_submissions'] += 1
            stat['submissions_with_errors'] += bool(visible)
            stat['submissions_with_deductions'] += q['final_units'] > 0
            stat['missing_questions'] += q['answer_state'] == 'missing_confirmed'
            stat['error_occurrences'] += len(visible)
            stat['causal_roots'] += len({f['root_cause_id'] for f in visible})
            stat['positive_candidate_roots'] += len({f['root_cause_id'] for f in visible if f['proposed_units'] > 0})
            stat['applied_units'] += q['final_units']
            total += q['final_units']
            for f in visible:
                wording = (plan or {}).get('findings', {}).get(f['finding_id'], f)
                details.append(dict(submission_id=sid, student_id=final['identity']['student_id'],
                    name=final['identity']['name'], question_id=qid, finding_id=f['finding_id'],
                    root_cause_id=f['root_cause_id'], kind=f['kind'], description=wording['description'],
                    impact=wording['impact'], correction=wording['correction'], correct_math=wording.get('correct_math', ''),
                    original_description=f['description'], original_impact=f['impact'], original_correction=f['correction'],
                    proposed_units=f['proposed_units'], applied_units=f['applied_units'],
                    proposed_points=format(unit * f['proposed_units'], 'f'), applied_points=format(unit * f['applied_units'], 'f'),
                    applied_reason=f['applied_reason'], review_state=f['review_state'],
                    region_ids=';'.join(f['region_ids']), source_path=final['source']['path'], effective_run_id=final['run_id']))
        score = max(Decimal(assignment['scoring']['floor_score']), Decimal(assignment['scoring']['initial_score']) - unit * total)
        if score != Decimal(final['release']['score']):
            raise ValueError('final score cannot be restored from deductions')
    rows = [dict(question_id=qid, **value, applied_points=format(unit * value['applied_units'], 'f'))
            for qid, value in stats.items()]
    return details, rows


def display_plan(folder):
    path = Path(folder) / 'feedback_plan.json'
    if not path.is_file():
        return None
    plan = read(path)
    if plan.get('final_record_sha256') != sha(Path(folder) / 'final.json'):
        raise ValueError('stale display plan must not enter reports')
    from feedback import verify_plan
    plan = verify_plan(plan, Path(folder) / 'final.json', scope=Path(folder).parent.parent / 'run_scope.json')
    return plan


def _collection_paths(directory, kind):
    directory = resolve(directory)
    if kind == 'submission':
        names = {'job.json', 'source.json', 'initial.json', 'initial.audit.json', 'initial.commit.json',
                 'teacher_rulings.json', 'teacher_rulings.provenance.json', 'final.json',
                 'final_dependencies.json', 'feedback_plan.json'}
        paths = [directory / name for name in names if (directory / name).is_file()]
    elif kind == 'reviews':
        paths = review_members(directory.parent)
    elif kind == 'lifecycle':
        paths = lifecycle_members(directory.parent)
    elif kind == 'policy_cases':
        paths = policy_members(directory.parent)
    elif kind == 'run':
        names = {'run_scope.json', 'manifest.jsonl', 'snapshot_manifest.json', 'clean_review_selection.json'}
        paths = [directory / name for name in names if (directory / name).is_file()]
    elif kind.startswith('file:'):
        name = kind.removeprefix('file:')
        if not name or Path(name).name != name or name in {'.', '..'}:
            raise ValueError('invalid individual export input path')
        path = directory / name
        paths = [path] if path.exists() else []
    else:
        raise ValueError('unknown export input collection')
    return sorted(rel(p) for p in paths)


def capture_decision_inputs(run):
    """Capture formal decisions before producing the mathematical report."""
    run = resolve(run)
    from frozen_runtime import select_archive
    members = run_members(run)
    files = binding(members)
    archived = bool(policy_members(run)) and select_archive(run, root=common.ROOT) is not None
    policy = capture_policy(run, archived=archived)
    merge_bindings(files, policy['bindings'])
    verify_binding(files)
    if run_members(run) != members:
        raise ValueError('decision input collection changed before export')
    return members, files, policy


def _capture_inputs(run, report, decision_snapshot):
    files, collections = {}, []
    def add(path):
        path = resolve(path)
        if path.is_file():
            merge_bindings(files, {rel(path): sha(path)})
    def collect(directory, kind):
        paths = _collection_paths(directory, kind)
        collections.append({'directory': rel(directory), 'kind': kind, 'paths': paths})
        for path in paths:
            add(path)
    members, decision_bindings, policy = decision_snapshot
    if run_members(run) != members:
        raise ValueError('decision input collection changed before export')
    merge_bindings(files, decision_bindings)
    collect(run, 'run')
    manifest = read(run / 'snapshot_manifest.json')
    for path in manifest.get('frozen_files', {}):
        add(path)
    from frozen_runtime import verify_for_run
    merge_bindings(files, verify_for_run(run, manifest.get('code_hashes', {}), root=common.ROOT))
    collect(run / 'policy_cases', 'policy_cases')
    for state in report['submissions']:
        folder = run / 'submissions' / state['submission_id']
        collect(folder, 'submission')
        collect(folder / 'reviews', 'reviews')
        collect(folder / 'lifecycle', 'lifecycle')
        source = resolve(state['source_path'])
        collect(source.parent, 'file:' + source.name)
        ledger = folder / 'final_dependencies.json'
        if state['state'] in {'ready', 'final'}:
            final_path = folder / 'final.json'
            final, final_digest = read_bound(final_path, files[rel(final_path)])
            data, _ = read_bound(ledger, files[rel(ledger)])
            if data['final_sha256'] != final_digest:
                raise ValueError('final dependency ledger does not match final bytes')
            dependencies = data['bindings']
            if any(state['submission_id'] in case['affected_submission_ids'] for case in policy['pending']):
                raise ValueError('report confirms a submission with a pending policy case')
            decisions = subject_policy_bindings(run, state['submission_id'], policy)
            merge_bindings(decisions, {rel(p): decision_bindings[rel(p)] for p in subject_decision_members(folder)})
            require_covered(dependencies, decisions)
            merge_bindings(files, verify_for_run(run, dependencies, root=common.ROOT))
            merge_bindings(files, {rel(resolve(final['source']['path'])): final['source']['sha256']})
    return {'files': files, 'collections': collections}


def _verify_inputs(bindings):
    if not isinstance(bindings, dict) or set(bindings) != {'files', 'collections'}:
        raise ValueError('export input bindings require files and collections')
    verify_binding(bindings['files'])
    for collection in bindings['collections']:
        if set(collection) != {'directory', 'kind', 'paths'}:
            raise ValueError('invalid export input collection')
        if _collection_paths(collection['directory'], collection['kind']) != collection['paths']:
            raise ValueError('export input collection changed: ' + collection['directory'])


def build_export_details(run_path, report, assignment, *, decision_snapshot=None):
    """Build detail/statistics data and bindings, without writing any CSV.

    A stale existing display plan is an error. Missing plans explicitly use the
    current final's original wording. Binding the path sets distinguishes an
    absent plan/stage from one that appears during the transaction.
    """
    run = resolve(run_path)
    if assignment != read(run / 'snapshot/assignment.json'):
        raise ValueError('report assignment differs from this run snapshot')
    if decision_snapshot is None:
        decision_snapshot = capture_decision_inputs(run)
    inputs = _capture_inputs(run, report, decision_snapshot)
    items = []
    for state in report['submissions']:
        if state['state'] in {'ready', 'final'}:
            folder = run / 'submissions' / state['submission_id']
            path = folder / 'final.json'
            final, _ = read_bound(path, inputs['files'][rel(path)])
            if final['submission_id'] != state['submission_id'] or final['release']['score'] != state.get('score'):
                raise ValueError('report state/final changed before export construction')
            items.append((final, display_plan(folder)))
    details, stats = detail_tables(items, assignment)
    _verify_inputs(inputs)
    return {'tables': {'findings_detail.csv': {'fields': DETAIL_FIELDS, 'rows': details},
                       'question_statistics.csv': {'fields': STAT_FIELDS, 'rows': stats}},
            'bindings': inputs, 'confirmed_submissions': len(items),
            'error_occurrences': len(details), 'question_rows': len(stats)}


def _csv_bytes(table):
    if not isinstance(table, dict) or set(table) != {'fields', 'rows'}:
        raise ValueError('export table requires fields and rows')
    fields, rows = table['fields'], table['rows']
    if not isinstance(fields, list) or not fields or len(set(fields)) != len(fields) or not all(isinstance(v, str) and v for v in fields):
        raise ValueError('invalid export table fields')
    if not isinstance(rows, list) or any(not isinstance(r, dict) or not set(r) <= set(fields) for r in rows):
        raise ValueError('invalid export table rows')
    stream = io.StringIO(newline='')
    writer = csv.DictWriter(stream, fieldnames=fields)
    writer.writeheader(); writer.writerows(rows)
    return stream.getvalue().encode('utf-8-sig')


def commit_export(run_path, tables, bindings):
    """Commit a complete checked version, then atomically switch one pointer.

    The four run-root CSVs are compatibility mirrors, not a transaction. On an
    interrupted mirror refresh, export.current.json still names the previous
    coherent version. Repeating the same data and bindings resumes the same
    immutable transaction; changed inputs never resume an old transaction.
    """
    run = resolve(run_path)
    if set(tables) != set(EXPORT_NAMES):
        raise ValueError('an export transaction requires all four tables')
    encoded = {name: _csv_bytes(tables[name]) for name in EXPORT_NAMES}
    _verify_inputs(bindings)
    plan = {'schema_version': '1.0', 'input_bindings': bindings,
            'tables': {name: {'sha256': hashlib.sha256(encoded[name]).hexdigest(),
                              'fields': tables[name]['fields'], 'rows': len(tables[name]['rows'])}
                       for name in EXPORT_NAMES}}
    # Mapping insertion order may differ after process recovery. Normalize the
    # exact metadata bytes as well as its identity, or the same transaction ID
    # could incorrectly reject an otherwise identical resumed plan.
    plan = json.loads(json.dumps(plan, ensure_ascii=False, sort_keys=True,
                                 separators=(',', ':'), allow_nan=False))
    digest = hashlib.sha256(json.dumps(plan, ensure_ascii=False, sort_keys=True,
                                      separators=(',', ':'), allow_nan=False).encode('utf-8')).hexdigest()
    transaction = 'export-' + digest[:24]
    versions = resolve(run / 'export_versions')
    if not versions.is_relative_to(run):
        raise ValueError('export versions directory leaves this run')
    staging, committed = versions / ('.staging-' + transaction), versions / transaction
    pointer_path = run / 'export.current.json'
    if not staging.resolve().is_relative_to(versions) or not committed.resolve().is_relative_to(versions):
        raise ValueError('export transaction path leaves the versions directory')
    plan_bytes = (json.dumps(plan, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode('utf-8')
    expected_manifest = {'schema_version': '1.0', 'state': 'checked_complete_export',
        'transaction': transaction, 'plan': plan,
        'files': {**{rel(committed / name): plan['tables'][name]['sha256'] for name in EXPORT_NAMES},
                  rel(committed / 'transaction.json'): hashlib.sha256(plan_bytes).hexdigest()}}
    if committed.exists():
        manifest = read(committed / 'export.manifest.json')
        if manifest != expected_manifest:
            raise ValueError('export transaction exists for different inputs')
        verify_binding(manifest['files'])
        if {p.name for p in committed.iterdir()} != set(EXPORT_NAMES) | {'transaction.json', 'export.manifest.json'}:
            raise ValueError('export version contains an unexpected file set')
        for name in EXPORT_NAMES:
            if sha(committed / name) != plan['tables'][name]['sha256']:
                raise ValueError('export version table differs from its plan')
    else:
        staging.mkdir(parents=True, exist_ok=True)
        if {p.name for p in staging.iterdir()} - set(EXPORT_NAMES) - {'transaction.json', 'export.manifest.json'}:
            raise ValueError('unexpected file in export staging directory')
        write_json(staging / 'transaction.json', plan, immutable=True)
        for name in EXPORT_NAMES:
            write_bytes(staging / name, encoded[name], immutable=True)
        _verify_inputs(bindings)
        manifest = expected_manifest
        for path, digest in manifest['files'].items():
            if sha(staging / Path(path).name) != digest:
                raise ValueError('export staging file differs from its planned bytes')
        write_json(staging / 'export.manifest.json', manifest, immutable=True)
        # Both resolved absolute targets must remain inside this run before the
        # directory rename. Keep failed staging/version directories as evidence.
        if not staging.resolve().is_relative_to(versions) or not committed.resolve().is_relative_to(versions):
            raise ValueError('export transaction path leaves the versions directory')
        os.replace(staging, committed)
    _verify_inputs(bindings)
    # A multi-file mirror refresh cannot be atomic. Canonical consumers always
    # resolve the immutable version through the pointer, switched only last.
    for name in EXPORT_NAMES:
        mirror = run / name
        if not mirror.is_file() or sha(mirror) != plan['tables'][name]['sha256']:
            write_bytes(mirror, encoded[name])
    _verify_inputs(bindings)
    pointer = {'schema_version': '1.0', 'transaction': transaction,
               'directory': rel(committed), 'manifest_sha256': sha(committed / 'export.manifest.json'),
               'canonical_tables': {name: rel(committed / name) for name in EXPORT_NAMES},
               'root_csvs': 'compatibility mirrors only; canonical export is this immutable version'}
    write_json(pointer_path, pointer)
    return {'transaction': transaction, 'directory': rel(committed), 'pointer': rel(pointer_path),
            'tables': pointer['canonical_tables'], 'mirrors': [rel(run / name) for name in EXPORT_NAMES]}


def export_details(run_path, report, assignment):
    """Compatibility entry point: export one complete four-table transaction."""
    built = build_export_details(run_path, report, assignment)
    rows, pending = [], []
    for state in report['submissions']:
        ready = state['state'] in {'ready', 'final'}
        rows.append({'submission_id': state['submission_id'], 'student_id': state.get('student_id', ''),
            'name': state.get('name', ''), 'state': state['state'],
            'confirmed_score': state.get('score') if ready else '', 'source_path': state['source_path']})
        if not ready:
            pending.append({'submission_id': state['submission_id'], 'state': state['state'],
                'details': json.dumps(state.get('pending', state.get('error', '')), ensure_ascii=False)})
    committed = commit_export(run_path, {**built['tables'], 'summary.csv': {'fields': SUMMARY_FIELDS, 'rows': rows},
                                        'needs_human.csv': {'fields': PENDING_FIELDS, 'rows': pending}}, built['bindings'])
    return {key: built[key] for key in ('confirmed_submissions', 'error_occurrences', 'question_rows')} | committed
