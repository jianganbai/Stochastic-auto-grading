"""Public CLI for a repository-local, Agent-operated grading workflow."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sys
import uuid

from common import ROOT, resolve, rel, read, sha, now, write_json, write_bytes, write_csv, binding, archive
import records
import configuration
import runfiles
import publication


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
    report = runfiles.scan(run_path)
    run = resolve(run_path)
    rows, pending = [], []
    for s in report['submissions']:
        ready = s['state'] in {'ready', 'final'}
        rows.append({'submission_id': s['submission_id'], 'name': s.get('name', ''),
                     'student_id': s.get('student_id', ''), 'state': s['state'],
                     'confirmed_score': s.get('score') if ready else '', 'source_path': s['source_path']})
        if not ready:
            pending.append({'submission_id': s['submission_id'], 'state': s['state'],
                            'details': json.dumps(s.get('pending', s.get('error', '')), ensure_ascii=False)})
    write_csv(run / 'summary.csv', rows, ['submission_id', 'student_id', 'name', 'state', 'confirmed_score', 'source_path'])
    write_csv(run / 'needs_human.csv', pending, ['submission_id', 'state', 'details'])
    return {'rows': len(rows), 'pending': len(pending), 'summary': rel(run / 'summary.csv')}


def ruling(args):
    job, run, ctx = runfiles.load_job(args.job)
    folder = resolve(job['output_dir'])
    source, question, reply = map(resolve, (args.record, args.question, args.reply))
    data = read(source)
    if any(d['authority'] != 'teacher' for d in data['decisions']):
        raise ValueError('ruling command only records explicit teacher replies')
    if not question.read_text(encoding='utf-8-sig').strip() or not reply.read_text(encoding='utf-8-sig').strip():
        raise ValueError('save the actual question and original reply first')
    records.finalize_record(folder / 'initial.json', runfiles.review_paths(folder), source, ctx)
    target = folder / 'teacher_rulings.json'
    archive(target)
    archive(folder / 'teacher_rulings.provenance.json')
    write_bytes(target, source.read_bytes())
    write_json(folder / 'teacher_rulings.provenance.json', {
        'recorded_at': now(), 'source_kind': 'explicit_user_reply', 'message_id': args.message_id or 'unavailable',
        'scope_and_replacement_note': args.note, 'bindings': binding([target, question, reply]),
        'limits': 'A stored text/hash is provenance bookkeeping; the Agent must truthfully copy the actual user reply.'})
    return {'submission_id': job['submission_id'], 'state': 'ruling recorded; finalize and regenerate affected feedback/QA'}


def parser():
    p = argparse.ArgumentParser(description='通用判题框架：程序管理证据与算分，Agent负责实际看图和数学判断。')
    sub = p.add_subparsers(dest='action', required=True)
    doctor = sub.add_parser('doctor', help='检查环境；不读取学生作答')
    doctor.add_argument('--environment')
    doctor.add_argument('--write-profile')
    init = sub.add_parser('init', help='按显式材料、规则和范围冻结新运行')
    for field in ('spec', 'scope', 'environment', 'run'):
        init.add_argument('--' + field, required=True)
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
    notes = sub.add_parser('seal-notes', help='保存独立观察；成功后才允许打开初判')
    for field in ('job', 'review-id', 'notes'):
        notes.add_argument('--' + field, required=True)
    for action, help_text in [('check', '只读核验阶段、依赖和下一动作'), ('finalize', '重算并保存final/status'),
                              ('select-clean-sample', '全部初判后抽取无问题样本'), ('export', '导出本轮汇总和未决清单')]:
        command = sub.add_parser(action, help=help_text)
        command.add_argument('--run', required=True)
        command.add_argument('--owner', default='current-controller')
    render = sub.add_parser('render', help='生成学生反馈及预览，不批准发布')
    render.add_argument('--run', required=True)
    render.add_argument('--ids', nargs='+')
    render.add_argument('--refresh', action='store_true', help='归档旧输出，按当前final重建计划')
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
    elif action == 'init':
        result = configuration.initialize(args.spec, args.scope, args.environment, args.run)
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
    elif action == 'check':
        result = runfiles.scan(args.run)
    elif action in {'finalize', 'select-clean-sample', 'export'}:
        with controller_lock(args.run, args.owner):
            result = (runfiles.scan(args.run, write=True) if action == 'finalize' else
                      runfiles.select_clean(args.run) if action == 'select-clean-sample' else export(args.run))
    elif action == 'render':
        result = publication.render_run(args.run, args.ids, refresh=args.refresh)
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
