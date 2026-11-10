"""One read-only recovery report for mathematical and output stages.

This module never renders, signs QA, finalizes, publishes or repairs files. A
mathematically ready record remains distinct from a currently delivered PDF.
Legacy inspection executes the run's exact archived check/QA implementations.
"""
from collections import Counter
from decimal import Decimal
import json
from pathlib import Path
import subprocess
import sys

from common import ROOT, resolve, rel, read, sha, verify_binding
from frozen_runtime import query, select_archive, verify_for_run


def _mathematics(run, archived):
    if archived:
        return query(run, 'check')
    from runfiles import scan
    return scan(run)


def _new_session(run):
    from publication import ValidationSession
    return ValidationSession(run)


def native_qa(run, folder, *, archived=False, session=None):
    """Mechanical inspection only; the legacy command omits every write flag."""
    if not archived:
        from publication import inspect_output
        return inspect_output(folder, session=session)
    command = [sys.executable, '-B', '-X', 'utf8', str(ROOT / '判卷工具/framework.py'),
               'qa', '--folder', str(folder)]
    result = subprocess.run(command, cwd=ROOT, text=True, encoding='utf-8',
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode:
        raise ValueError(result.stderr.strip() or result.stdout.strip() or 'legacy mechanical QA failed')
    return json.loads(result.stdout)


def _topology(run):
    patterns = ('submissions/*/reviews/*.review.json', 'submissions/*/reviews/*.supplemental.json',
                'submissions/*/lifecycle/**/*.json', 'policy_cases/**/*.json',
                'submissions/*/teacher_rulings*.json')
    return tuple(sorted({p.relative_to(run).as_posix() for pattern in patterns
                         for p in run.glob(pattern) if p.is_file()}))


def _decision_files(run):
    from aggregation import decision_files
    return decision_files(run)


def _policy_report(run, archived):
    if not list((run / 'policy_cases').rglob('*.json')):
        return {'pending': [], 'patterns': [], 'bindings': {}}
    if archived:
        return query(run, 'policy-status')
    from stewardship import policy_state
    state = policy_state(run)
    return {'pending': state['pending'], 'patterns': state['patterns'],
            'bindings': {rel(p): sha(p) for p in state['dependencies']}}


def _relevant_decisions(run, sid, policies):
    folder, policy_root = run / 'submissions' / sid, run / 'policy_cases'
    known_ids = {c['case_id'] for c in policies['pending'] + policies['patterns']}
    relevant_ids = {c['case_id'] for c in policies['pending'] + policies['patterns']
                    if sid in c['affected_submission_ids'] or c.get('scope_kind') == 'general'}
    selected = []
    for path in _decision_files(run):
        if path.is_relative_to(folder):
            selected.append(path)
        elif path.is_relative_to(policy_root):
            parts = path.relative_to(policy_root).parts
            case_id = path.stem if parts[0] == 'catalog' else parts[0]
            # Unknown policy files are not allowed to disappear merely because
            # they do not match a recognized case. Relevant registered cases
            # include their complete resolution history and registration.
            if case_id in relevant_ids or case_id not in known_ids:
                selected.append(path)
    return selected


def _error(exc):
    return type(exc).__name__ + ': ' + str(exc)


def _capture(proof, paths):
    for path in paths:
        path = resolve(path)
        proof[rel(path)] = sha(path)


def _run_evidence(run, items, proof):
    physical = verify_for_run(run, items, root=ROOT)
    proof.update(physical)
    return physical


def _release_candidates(parent, run):
    candidates = []
    if not parent.is_dir():
        return candidates
    for directory in sorted(p for p in parent.iterdir() if p.is_dir()):
        path = directory / ('transaction.json' if directory.name.startswith('.staging-') else 'release.json')
        if not path.is_file():
            continue
        try:
            data = read(path)
            plan = data.get('plan', data)
            if plan.get('run') == rel(run) and isinstance(plan.get('transaction'), str):
                candidates.append({'transaction': plan['transaction'], 'path': rel(directory),
                    'state': 'staging' if directory.name.startswith('.staging-') else 'committed_without_current'})
        except (ValueError, OSError, TypeError):
            # Candidates are hints, never evidence that any transaction passed.
            candidates.append({'path': rel(directory), 'state': 'unreadable_transaction'})
    return candidates


def _release_context(run, assignment, scope, proof):
    phase = 'calibration' if scope.get('phase') == 'calibration' else 'production'
    parent = ROOT / 'output' / assignment['assignment_id'] / run.name / phase
    pointer_path = parent / 'current.json'
    result = {'parent': parent, 'pointer': pointer_path, 'students': {}, 'bindings': {},
              'directory': None, 'error': None, 'candidates': []}
    if not pointer_path.is_file():
        result['candidates'] = _release_candidates(parent, run)
        return result
    try:
        pointer = read(pointer_path)
        directory = resolve(pointer['directory'])
        if directory.parent != parent.resolve() or pointer.get('phase') != phase:
            raise ValueError('current release pointer leaves its run/phase directory')
        path = directory / 'release.json'
        data = read(path)
        if sha(path) != pointer['release_sha256'] or data.get('state') != 'local_delivery_checked':
            raise ValueError('current release manifest/hash is invalid')
        plan = data['plan']
        if plan.get('run') != rel(run) or plan.get('phase') != phase:
            raise ValueError('native release run/phase differs')
        _run_evidence(run, data['files'], proof)
        _run_evidence(run, plan['bindings'], proof)
        students = plan['students']
        ids = [s['submission_id'] for s in students]
        if len(ids) != len(set(ids)):
            raise ValueError('native release has duplicate submissions')
        result.update(students={s['submission_id']: s for s in students},
                      bindings=plan['bindings'], directory=directory)
        _capture(proof, [pointer_path, path])
    except (ValueError, OSError, KeyError, TypeError) as exc:
        result['error'] = _error(exc)
    return result


def _output(state, stage, reason, next_action, commands=(), **extra):
    return {'output_state': state, 'stage': stage, 'reason': reason,
            'next_action': next_action, 'suggested_commands': list(commands), **extra}


def _qa_command(folder):
    return ['qa', '--folder', rel(folder)]


def _math_pending(run, state, folder):
    status = state['state']
    existing = any((folder / name).exists() for name in ('feedback.pdf', 'qa.json'))
    actions = {
        'queued': '先prepare，再实际阅读原图并接收完整初判。',
        'prepared': '继续实际原图阅读，保存并接收完整初判和audit。',
        'needs_review': '补足另一判断者的必要独立复核，先封存观察再对照。',
        'needs_zero_unit_review': '确认或撤销全部零单位错误事实和措辞。',
        'awaits_sampling': '补齐有效initial后选择抽样，再完成必要复核。',
        'sampling_invalid': '恢复原抽样依赖，不跳过绑定或自行重抽。',
        'needs_finalize': '依赖已闭合后finalize，再处理反馈。',
        'stale_final': '核对追加判断和依赖后finalize，再重建受影响反馈。',
        'needs_human': '查看具体案件和证据，取得真实人工答复；其余已授权工作继续。',
        'missing_invalid_or_stale': '恢复明确缺失或损坏的原文件，不判学生缺答。',
    }
    action = actions.get(status, '先解决本份数学阶段及依赖，再重新只读检查。')
    commands = [['finalize', '--run', rel(run)]] if status in {'needs_finalize', 'stale_final'} else []
    return _output('stale' if existing else 'blocked', 'mathematics',
                   'Mathematical state is ' + status + '; old outputs are not current delivery evidence.',
                   action, commands)


def _inspect_subject(run, state, archived, session, released, policies, proof):
    folder = run / 'submissions' / state['submission_id']
    if state['state'] not in {'ready', 'final'}:
        return _math_pending(run, state, folder)
    required = ('final.json', 'final_dependencies.json', 'feedback.pdf', 'feedback_plan.json', 'feedback_layout.json')
    missing = [name for name in required if not (folder / name).is_file()]
    if missing or not list((folder / 'feedback_preview').glob('page-*.png')):
        return _output('render_needed', 'render', 'Missing render components: ' + ', '.join(missing or ['feedback_preview']),
                       '从当前有效final生成反馈和全部预览，随后实际逐页验看。',
                       [['render', '--run', rel(run), '--ids', state['submission_id'], '--refresh']])
    final_path, plan_path = folder / 'final.json', folder / 'feedback_plan.json'
    final, plan = read(final_path), read(plan_path)
    if plan.get('final_record_sha256') != sha(final_path):
        return _output('stale', 'render', 'Feedback plan is bound to an older final.',
                       '保留旧输出，按当前final刷新反馈计划和PDF，再重新验看。',
                       [['render', '--run', rel(run), '--ids', state['submission_id'], '--refresh']])
    ledger = read(folder / 'final_dependencies.json')
    if ledger.get('final_sha256') != sha(final_path):
        return _output('stale', 'mathematics', 'Final dependency ledger does not match final bytes.',
                       '先恢复或重算final及依赖，不签署旧反馈。', [['check', '--run', rel(run)]])
    decisions = _relevant_decisions(run, state['submission_id'], policies)
    if any(ledger['bindings'].get(rel(p)) != sha(p) for p in decisions):
        return _output('stale', 'mathematics', 'An applicable decision sidecar is not covered by current final dependencies.',
                       '核对新增案件、追加事件或补充复核，按合法流程重算final，不忽略决策文件。',
                       [['check', '--run', rel(run)]])
    _run_evidence(run, ledger['bindings'], proof)
    _capture(proof, [final_path, folder / 'final_dependencies.json', plan_path, folder / 'feedback_layout.json'])
    qa_path = folder / 'qa.json'
    stored = read(qa_path) if qa_path.is_file() else None
    if stored is not None:
        try:
            _run_evidence(run, stored['bindings'], proof)
        except (ValueError, OSError, KeyError, TypeError) as exc:
            return _output('stale', 'qa', 'Stored QA dependencies are stale: ' + _error(exc),
                           '先运行只读QA检查；修复受影响输出后实际逐页验看并重新签署。', [_qa_command(folder)])
        _capture(proof, [qa_path])
    try:
        current = native_qa(run, folder, archived=archived, session=session)
    except FileNotFoundError as exc:
        return _output('render_needed', 'render', 'Mechanical QA found missing render evidence: ' + _error(exc),
                       '补齐当前PDF对应的反馈组件和预览，再实际逐页验看。',
                       [['render', '--run', rel(run), '--ids', state['submission_id'], '--refresh']])
    except (ValueError, OSError, KeyError, TypeError, RuntimeError) as exc:
        return _output('stale', 'qa', 'Mechanical QA could not validate current output: ' + _error(exc),
                       '保留现场，检查具体输出或依赖错误后再验看，不自动修复或签署。', [_qa_command(folder)])
    _run_evidence(run, current['bindings'], proof)
    if current.get('issues'):
        return _output('qa_failed', 'qa', 'Current mechanical QA reports issues.',
                       '修复列出的输出问题，重新生成并实际逐页验看。', [_qa_command(folder)],
                       issues=current['issues'])
    if stored is None:
        return _output('qa_needed', 'qa', 'No visual QA signature exists for the current output.',
                       '实际查看当前全部预览页后，由真实验看者签署QA。', [_qa_command(folder)])
    if stored.get('status') == 'failed' or stored.get('issues'):
        return _output('qa_failed', 'qa', 'Stored visual QA has unresolved issues.',
                       '处理上次验看问题，再实际逐页复验并签署当前版本。', [_qa_command(folder)],
                       issues=stored.get('issues', []))
    if stored.get('status') != 'passed' or stored.get('all_pages_actually_viewed') is not True:
        return _output('qa_needed', 'qa', 'Stored QA is not a passing all-page visual signature.',
                       '实际查看当前全部预览页后，由真实验看者签署QA。', [_qa_command(folder)])
    if stored['bindings'] != current['bindings']:
        return _output('stale', 'qa', 'Current QA evidence set differs from the signed version.',
                       '核查新增或变化的输出依赖，实际逐页验看并重签当前版本。', [_qa_command(folder)])
    if released['error']:
        return _output('stale', 'release', released['error'],
                       '恢复原发布指针/清单或核实后建立新本地发布版本，不复用损坏交付。',
                       [['release', '--run', rel(run)]])
    native = released['students'].get(state['submission_id'])
    if native is None:
        candidates = released['candidates']
        action = ('检查已有事务，确认相同输入和选择后用原--transaction恢复发布。' if candidates else
                  '运行本地发布预检，通过后将此份纳入新的本地发布版本。')
        return _output('release_needed', 'release', 'No current native release includes this QA-passed submission.',
                       action, [['release', '--run', rel(run)]], recovery_candidates=candidates)
    filename = native['filename']
    copy = resolve(released['directory'] / filename)
    if copy.parent != released['directory']:
        raise ValueError('released PDF filename leaves its committed directory')
    if (native['sha256'] != sha(folder / 'feedback.pdf') or sha(copy) != native['sha256'] or
            Decimal(native['score']) != Decimal(final['release']['score'])):
        return _output('stale', 'release', 'Released PDF/score differs from the current final and feedback.',
                       '按当前有效反馈重新发布；原交付版本保留。', [['release', '--run', rel(run)]])
    bound = released['bindings']
    if (bound.get(rel(qa_path)) != sha(qa_path) or any(bound.get(p) != digest for p, digest in stored['bindings'].items())
            or any(bound.get(rel(p)) != sha(p) for p in decisions)):
        return _output('stale', 'release', 'Native release does not bind every current QA dependency.',
                       '对当前QA版本重新进行发布预检并建立新本地交付。', [['release', '--run', rel(run)]])
    _capture(proof, [copy])
    return _output('delivered', 'complete', 'Current final, rendered output, signed QA and native release all agree.',
                   '无需重做本份；有新输入或裁定时沿依赖链重新核验。', released_pdf=rel(copy))


def inspect_run(run_path):
    """Return all recovery stages without changing any persistent byte."""
    run = resolve(run_path)
    result = {'run': rel(run), 'read_only': True, 'runtime': None, 'state': 'needs_work',
              'mathematics': None, 'output_counts': {}, 'global_errors': [], 'submissions': []}
    proof, session = {}, None
    try:
        topology = _topology(run)
        archive = select_archive(run, root=ROOT)
        archived = archive is not None
        result['runtime'] = 'archived' if archived else 'current'
        manifest = read(run / 'snapshot_manifest.json')
        new_inputs = _decision_files(run)
        if new_inputs and not {'判卷工具/lifecycle.py', '判卷工具/stewardship.py'} <= set(manifest['code_hashes']):
            raise ValueError('legacy runtime cannot interpret new decision sidecars; use an explicit new-protocol run')
        mathematical = _mathematics(run, archived)
        result['mathematics'] = mathematical
        if not isinstance(mathematical.get('submissions'), list):
            raise ValueError('native check returned no per-submission states')
        assignment, scope = read(run / 'snapshot/assignment.json'), read(run / 'run_scope.json')
        policies = _policy_report(run, archived)
        _run_evidence(run, policies['bindings'], proof)
        _capture(proof, [run / 'snapshot_manifest.json', run / 'snapshot/assignment.json', run / 'run_scope.json'])
        if archive is not None:
            _capture(proof, [archive, archive.with_suffix('.json')])
        if not archived and any(s['state'] in {'ready', 'final'} for s in mathematical['submissions']):
            session = _new_session(run)
        released = _release_context(run, assignment, scope, proof)
        if released['error']:
            result['global_errors'].append({'stage': 'release', 'error': released['error'], 'fatal': False})
    except (ValueError, OSError, KeyError, TypeError, RuntimeError) as exc:
        result.update(state='global_error')
        result['global_errors'].append({'stage': 'shared', 'error': _error(exc), 'fatal': True,
            'next_action': '恢复共享规则、清单或精确旧runtime；保留现场，不重签哈希或自动修复。'})
        return result
    for mathematical_state in mathematical['submissions']:
        row = {'submission_id': mathematical_state['submission_id'],
               'mathematical_state': mathematical_state['state'],
               'source_path': mathematical_state.get('source_path', '')}
        try:
            row.update(_inspect_subject(run, mathematical_state, archived, session, released, policies, proof))
        except (ValueError, OSError, KeyError, TypeError, RuntimeError, ArithmeticError) as exc:
            row.update(_output('stale', 'output', _error(exc),
                '保留该份现场，恢复明确损坏或缺失的输出依赖；其余份继续检查。'))
        result['submissions'].append(row)
    try:
        if session is not None:
            session.verify()
        verify_binding(proof)
        if _topology(run) != topology:
            raise ValueError('decision/policy membership changed during recovery inspection')
    except (ValueError, OSError, KeyError, TypeError, RuntimeError) as exc:
        result['state'] = 'global_error'
        result['global_errors'].append({'stage': 'inputs_changed', 'error': _error(exc), 'fatal': True,
            'next_action': '报告期间输入变化，重新只读检查；本次不确认交付状态。'})
        for row in result['submissions']:
            if row['output_state'] != 'blocked':
                row.update(_output('stale', 'inputs_changed', _error(exc), '输入稳定后重新只读检查。'))
    result['output_counts'] = dict(Counter(s['output_state'] for s in result['submissions']))
    if result['state'] != 'global_error':
        result['state'] = ('empty' if not result['submissions'] else 'complete'
                           if all(s['output_state'] == 'delivered' for s in result['submissions']) else 'needs_work')
    return result
