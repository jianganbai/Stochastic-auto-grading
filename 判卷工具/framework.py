"""Public CLI for a repository-local, Agent-operated grading workflow."""
import argparse
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
import uuid

if __name__ == '__main__':
    from frozen_runtime import maybe_dispatch
    try:
        _legacy_exit = maybe_dispatch(sys.argv[1:])
    except (ValueError, OSError, KeyError) as _error:
        print(type(_error).__name__ + ': ' + str(_error), file=sys.stderr)
        raise SystemExit(2)
    if _legacy_exit is not None:
        raise SystemExit(_legacy_exit)

from common import ROOT, resolve, rel, read, sha, now, write_json, write_bytes, write_csv, binding, archive
import records
import configuration


@contextmanager
def controller_lock(run_path, owner):
    run = resolve(run_path)
    lock = run / '.controller.lock'
    value = {'owner': owner, 'pid': os.getpid(), 'started_at': now(), 'token': uuid.uuid4().hex}
    try:
        with lock.open('x', encoding='utf-8') as handle:
            json.dump(value, handle, ensure_ascii=False)
    except FileExistsError:
        raise ValueError('controller lock exists; inspect old owner/process before unlock: ' + rel(lock))
    try:
        yield
    finally:
        if lock.exists() and read(lock).get('token') == value['token']:
            lock.unlink()


def export(run_path):
    import runfiles
    import reporting
    run = resolve(run_path)
    decisions = reporting.capture_decision_inputs(run)
    report = runfiles.scan(run)
    rows, pending = [], []
    for s in report['submissions']:
        ready = s['state'] in {'ready', 'final'}
        rows.append({'submission_id': s['submission_id'], 'name': s.get('name', ''),
                     'student_id': s.get('student_id', ''), 'state': s['state'],
                     'confirmed_score': s.get('score') if ready else '', 'source_path': s['source_path']})
        if not ready:
            pending.append({'submission_id': s['submission_id'], 'state': s['state'],
                            'details': json.dumps(s.get('pending', s.get('error', '')), ensure_ascii=False)})
    assignment = read(run / 'snapshot/assignment.json')
    built = reporting.build_export_details(run, report, assignment, decision_snapshot=decisions)
    tables = {**built['tables'],
              'summary.csv': {'fields': reporting.SUMMARY_FIELDS, 'rows': rows},
              'needs_human.csv': {'fields': reporting.PENDING_FIELDS, 'rows': pending}}
    committed = reporting.commit_export(run, tables, built['bindings'])
    return {'rows': len(rows), 'pending': len(pending),
            'summary': committed['tables']['summary.csv'],
            **{k: built[k] for k in ('confirmed_submissions', 'error_occurrences', 'question_rows')},
            **committed}


def ruling(args):
    from evidence import capture
    import runfiles
    from text_integrity import validate_new_text

    job, run, ctx = runfiles.load_job(args.job)
    folder = resolve(job['output_dir'])
    inputs = []
    texts = {}
    for field in ('record', 'question', 'reply'):
        path = resolve(getattr(args, field))
        draft = path.read_bytes()
        try:
            texts[field] = draft.decode('utf-8-sig')
        except UnicodeDecodeError as exc:
            raise ValueError(f'ruling.{field}: input must be UTF-8 ({rel(path)})') from exc
        inputs.append((path, sha256(draft).hexdigest()))
    data = json.loads(texts['record'])
    validate_new_text({**texts, 'record': data, 'scope_and_replacement_note': args.note,
                       'message_id': args.message_id}, label='ruling')
    if any(d['authority'] != 'teacher' for d in data['decisions']):
        raise ValueError('ruling command only records explicit teacher replies')
    if not texts['question'].strip() or not texts['reply'].strip():
        raise ValueError('save the actual question and original reply first')
    provenance = [capture(run, path, digest) for path, digest in inputs]
    source, question, reply = (resolve(item['path']) for item in provenance)
    records.finalize_record(folder / 'initial.json', runfiles.review_paths(folder), source, ctx)
    target = folder / 'teacher_rulings.json'
    archive(target)
    archive(folder / 'teacher_rulings.provenance.json')
    write_bytes(target, source.read_bytes())
    write_json(folder / 'teacher_rulings.provenance.json', {
        'recorded_at': now(), 'source_kind': 'explicit_user_reply', 'message_id': args.message_id or 'unavailable',
        'scope_and_replacement_note': args.note, 'bindings': binding([target, question, reply]),
        'evidence_sources': {item['source_path']: item['path'] for item in provenance[1:]},
        'limits': 'A stored text/hash is provenance bookkeeping; the Agent must truthfully copy the actual user reply.'})
    return {'submission_id': job['submission_id'], 'state': 'ruling recorded; finalize and regenerate affected feedback/QA'}


def parser():
    p = argparse.ArgumentParser(description='通用判题框架：程序管理证据与算分，Agent负责实际看图和数学判断。')
    sub = p.add_subparsers(dest='action', required=True)
    doctor = sub.add_parser('doctor', help='检查环境；不读取学生作答')
    doctor.add_argument('--environment')
    doctor.add_argument('--write-profile')
    init = sub.add_parser('init', help='按显式材料、规则和范围冻结新运行')
    late = sub.add_parser('init-supplement', help='基于明确的原交付和补交范围冻结新批次')
    for command in (init, late):
        for field in ('spec', 'scope', 'environment', 'run'):
            command.add_argument('--' + field, required=True)
    late.add_argument('--base', required=True, help='明确选定的已发布版本目录')
    late.add_argument('--policy-run', help='所选原交付中的政策来源运行')
    late.add_argument('--replacements', help='经授权的新源路径到旧提交ID的JSON映射')
    evidence = sub.add_parser('freeze-evidence', help='在读取前冻结本地补充证据')
    evidence.add_argument('--run', required=True)
    evidence.add_argument('--source', required=True)
    evidence.add_argument('--sha256')
    prepare = sub.add_parser('prepare', help='准备页图和文字；不判题')
    group = prepare.add_mutually_exclusive_group(required=True)
    group.add_argument('--job')
    group.add_argument('--run')
    initial = sub.add_parser('accept-initial', help='校验并接收初判和质量检查记录')
    review = sub.add_parser('accept-review', help='校验并接收独立复核及检查记录')
    for command in (initial, review):
        for field in ('job', 'record', 'audit'):
            command.add_argument('--' + field, required=True)
    review.add_argument('--notes-receipt', required=True)
    supplement = sub.add_parser('accept-supplemental-review', help='引用既有封存观察追加复核；不计为新的盲审')
    for field in ('job', 'record', 'audit', 'notes-receipt'):
        supplement.add_argument('--' + field, required=True)
    supplement.add_argument('--attest-prior-exposure', action='store_true', required=True,
                            help='如实披露已接触初判；引用旧观察不计新盲审')
    for action in ('record-event', 'record-adjustment'):
        command = sub.add_parser(action, help='追加有绑定依据的状态/计分记录，不改历史判断')
        command.add_argument('--job', required=True)
        command.add_argument('--record', required=True)
        command.add_argument('--question')
        command.add_argument('--reply')
    for action in ('open-policy-case', 'resolve-policy-case', 'record-improvement'):
        command = sub.add_parser(action, help='即时保存人工案件、评分模式或改进上下文')
        command.add_argument('--run', required=True)
        command.add_argument('--record', required=True)
        if action == 'resolve-policy-case':
            command.add_argument('--question', required=True)
            command.add_argument('--reply', required=True)
    packet = sub.add_parser('worker-packet', help='生成绑定当前有效政策的初判/盲审安全阅读包')
    packet.add_argument('--job', required=True)
    packet.add_argument('--role', choices=['initial', 'blind_review', 'review'], required=True)
    policy_status = sub.add_parser('policy-status', help='只读检查待答复案件与当前有效评分模式')
    policy_status.add_argument('--run', required=True)
    aggregate = sub.add_parser('aggregate', help='按显式有效集合合并补交/替代版本，默认只预检')
    aggregate.add_argument('--selection', required=True)
    aggregate.add_argument('--write', action='store_true')
    merge = sub.add_parser('merge-supplement', help='校验并更新含补交的本地合并版本')
    merge.add_argument('--run', required=True)
    merge.add_argument('--transaction', required=True)
    merge.add_argument('--write', action='store_true')
    merge.add_argument('--policy-equivalence-note')
    merge.add_argument('--policy-evidence', action='append', default=[])
    notes = sub.add_parser('seal-notes', help='保存独立观察；成功后才允许打开初判')
    for field in ('job', 'review-id', 'notes'):
        notes.add_argument('--' + field, required=True)
    for action, help_text in [('check', '只读核验阶段、依赖和下一动作'), ('finalize', '重算并保存final/status'),
                              ('select-clean-sample', '全部初判后抽取无问题样本'), ('export', '导出本轮汇总和未决清单')]:
        command = sub.add_parser(action, help=help_text)
        command.add_argument('--run', required=True)
        command.add_argument('--owner', default='current-controller')
        if action == 'check':
            command.add_argument('--include-output', action='store_true',
                                 help='一次只读报告数学、反馈、视觉QA及本地发布恢复状态')
    render = sub.add_parser('render', help='生成学生反馈及预览，不批准发布')
    render.add_argument('--run', required=True)
    render.add_argument('--ids', nargs='+')
    render.add_argument('--refresh', action='store_true', help='归档旧输出，按当前final重建计划')
    render.add_argument('--environment', help='显式选择本次反馈渲染环境文件')
    probe = sub.add_parser('probe-feedback', help='用实际渲染器检查确认姓名及排版环境')
    probe.add_argument('--run', required=True)
    probe.add_argument('--ids', nargs='+')
    probe.add_argument('--environment')
    qa = sub.add_parser('qa', help='默认只读机械检查；实际逐页验看后才可签署QA')
    qa.add_argument('--folder', required=True)
    qa.add_argument('--reviewer')
    qa.add_argument('--attest-all-pages-viewed', action='store_true')
    qa.add_argument('--visual-issues', help='实际看图发现的问题JSON数组')
    release = sub.add_parser('release', help='默认预检；--write提交本地交付版本，不外发')
    release.add_argument('--run', required=True)
    release.add_argument('--ids', nargs='+')
    release.add_argument('--write', action='store_true')
    release.add_argument('--transaction', help='指定已中断事务ID以恢复')
    release.add_argument('--owner', default='current-controller')
    rule = sub.add_parser('record-ruling', help='登记真实教师问答和显式裁定；不推测教师决定')
    for field in ('job', 'record', 'question', 'reply', 'note'):
        rule.add_argument('--' + field, required=True)
    rule.add_argument('--message-id')
    unlock = sub.add_parser('unlock', help='核实旧主控停止后显式回收锁')
    unlock.add_argument('--run', required=True)
    unlock.add_argument('--reason', required=True)
    unlock.add_argument('--confirm-owner-stopped', action='store_true')
    return p


def main(argv=None):
    args = parser().parse_args(argv)
    action = args.action
    if action == 'doctor':
        result = configuration.doctor(args.environment, write_profile=args.write_profile)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get('required_python_ok') else 1
    import runfiles
    import publication
    if action == 'init':
        result = configuration.initialize(args.spec, args.scope, args.environment, args.run)
    elif action == 'init-supplement':
        scope = read(resolve(args.scope))
        if scope['selection']['kind'] != 'allowlist':
            raise ValueError('supplement requires an explicit source allowlist')
        result = configuration.initialize(args.spec, args.scope, args.environment, args.run,
            supplement={'base': args.base, 'policy_run': args.policy_run,
                        'replacements': read(resolve(args.replacements)) if args.replacements else {}})
    elif action == 'freeze-evidence':
        from evidence import capture
        run, _, _ = runfiles.load_run(args.run)
        result = capture(run, args.source, args.sha256)
    elif action == 'prepare':
        if args.job:
            result = runfiles.prepare(args.job)
        else:
            _, _, entries = runfiles.load_run(args.run)
            result = []
            for e in entries:
                try:
                    result.append(runfiles.prepare(resolve(e['output_dir']) / 'job.json'))
                except Exception as exc:
                    result.append({'submission_id': e['submission_id'], 'state': 'technical_error', 'error': str(exc)})
    elif action == 'accept-initial':
        result = runfiles.accept_initial(args.job, args.record, args.audit)
    elif action == 'seal-notes':
        result = runfiles.seal_notes(args.job, args.review_id, args.notes)
    elif action == 'accept-review':
        result = runfiles.accept_review(args.job, args.record, args.audit, args.notes_receipt)
    elif action == 'accept-supplemental-review':
        result = runfiles.accept_supplemental_review(args.job, args.record, args.audit, args.notes_receipt,
                                                   prior_exposure=args.attest_prior_exposure)
    elif action in {'record-event', 'record-adjustment'}:
        import lifecycle
        job, run, _ = runfiles.load_job(args.job)
        with controller_lock(run, 'append-only-record-writer'):
            operation = lifecycle.record_event if action == 'record-event' else lifecycle.record_adjustment
            result = operation(args.job, args.record, args.question, args.reply)
    elif action in {'open-policy-case', 'resolve-policy-case', 'record-improvement'}:
        import stewardship
        with controller_lock(args.run, 'policy-and-improvement-writer'):
            result = (stewardship.resolve_policy_case(args.run, args.record, args.question, args.reply)
                      if action == 'resolve-policy-case' else
                      stewardship.open_policy_case(args.run, args.record) if action == 'open-policy-case'
                      else stewardship.record_improvement(args.run, args.record))
    elif action == 'worker-packet':
        import stewardship
        result = stewardship.build_worker_packet(args.job, args.role)
    elif action == 'policy-status':
        import stewardship
        state = stewardship.policy_state(args.run)
        result = {key: state[key] for key in ('pending', 'patterns', 'bindings', 'case_bindings', 'global_bindings')}
    elif action == 'aggregate':
        import aggregation
        result = aggregation.aggregate(args.selection, write=args.write)
    elif action == 'merge-supplement':
        import supplements
        run = resolve(args.run)
        options = {'write': args.write, 'policy_note': args.policy_equivalence_note,
                   'policy_evidence': args.policy_evidence}
        if args.write:
            parent = ROOT / 'output' / run.parent.name / 'combined'
            parent.mkdir(parents=True, exist_ok=True)
            with controller_lock(parent, 'combined-delivery-writer'):
                result = supplements.merge(run, args.transaction, **options)
        else:
            result = supplements.merge(run, args.transaction, **options)
    elif action == 'check':
        if args.include_output:
            import recovery
            result = recovery.inspect_run(args.run)
        else:
            result = runfiles.scan(args.run)
    elif action in {'finalize', 'select-clean-sample', 'export'}:
        with controller_lock(args.run, args.owner):
            result = (runfiles.scan(args.run, write=True) if action == 'finalize' else
                      runfiles.select_clean(args.run) if action == 'select-clean-sample' else export(args.run))
    elif action == 'render':
        result = publication.render_run(args.run, args.ids, refresh=args.refresh, environment=args.environment)
    elif action == 'probe-feedback':
        result = publication.probe_feedback(args.run, args.ids, environment=args.environment)
    elif action == 'qa':
        if args.attest_all_pages_viewed:
            result = publication.accept_qa(args.folder, args.reviewer or '', True,
                     read(resolve(args.visual_issues)) if args.visual_issues else None)
        else:
            result = publication.inspect_output(args.folder)
    elif action == 'release':
        if args.write:
            with controller_lock(args.run, args.owner):
                result = publication.release(args.run, args.ids, write=True, transaction=args.transaction)
        else:
            result = publication.release(args.run, args.ids)
    elif action == 'record-ruling':
        job, run, _ = runfiles.load_job(args.job)
        with controller_lock(run, 'teacher-reply-recorder'):
            result = ruling(args)
    elif action == 'unlock':
        if not args.confirm_owner_stopped:
            raise ValueError('first verify the old process/Agent stopped, then pass --confirm-owner-stopped')
        lock = resolve(args.run) / '.controller.lock'
        data = read(lock)
        write_json(lock.parent / 'history' / ('reclaimed-lock-' + uuid.uuid4().hex + '.json'),
                   {'old_lock': data, 'reason': args.reason, 'reclaimed_at': now()}, immutable=True)
        lock.unlink()
        result = {'state': 'lock reclaimed', 'previous_owner': data['owner']}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if action in {'prepare', 'render'} and isinstance(result, list) and any(r.get('state') in {'technical_error', 'output_error'} for r in result):
        return 1
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (ValueError, OSError, KeyError) as exc:
        print(type(exc).__name__ + ': ' + str(exc), file=sys.stderr)
        raise SystemExit(2)
