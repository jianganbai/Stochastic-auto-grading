"""Synthetic coverage for text accepted by record-ruling."""

import subprocess
import sys
import unittest

import common
import runfiles
from tests import test_workflow as workflow_tests


class RulingTextTest(unittest.TestCase):
    setUp = workflow_tests.WorkflowTest.setUp
    start_run = workflow_tests.WorkflowTest.start_run
    accept_all = workflow_tests.WorkflowTest.accept_all
    audit = workflow_tests.WorkflowTest.audit
    review_drafts = workflow_tests.WorkflowTest.review_drafts
    review_all = workflow_tests.WorkflowTest.review_all
    closed_run = workflow_tests.WorkflowTest.closed_run

    def test_damaged_replacement_leaves_accepted_ruling_and_evidence_valid(self):
        self.closed_run()
        folder = self.folders[0]
        initial = common.read(folder / 'initial.json')
        ruling = {key: initial[key] for key in ('assignment_id', 'run_id', 'submission_id',
                                                'config_sha256', 'rubric_sha256')}
        ruling.update(initial_record_sha256=common.sha(folder / 'initial.json'),
                      source_sha256=initial['source']['sha256'])
        decision = {'target': 'question', 'target_id': '2', 'decision': 'passed',
                    'actor_id': 'synthetic-teacher', 'authority': 'teacher', 'reason': '确认此处按原口径处理。'}
        ruling['decisions'] = [decision]
        record, question, reply = (self.root / name for name in ('ruling.json', 'question.txt', 'reply.txt'))
        normal_question = '老师，这处计算可以保留吗？\nIs this allowed?\n“对吗???”'
        normal_reply = '可以保留。'
        normal_note = '仅适用于本份合成记录。'
        command = [sys.executable, '-B', '-X', 'utf8', str(self.root / '判卷工具/framework.py'),
                   'record-ruling', '--job', str(folder / 'job.json'), '--record', str(record),
                   '--question', str(question), '--reply', str(reply)]

        def submit(reason=decision['reason'], question_text=normal_question, reply_text=normal_reply, note=normal_note):
            decision['reason'] = reason
            common.write_json(record, ruling)
            question.write_text(question_text, encoding='utf-8-sig')
            reply.write_bytes(reply_text if isinstance(reply_text, bytes) else reply_text.encode('utf-8'))
            return subprocess.run([*command, '--note', note], cwd=self.root, capture_output=True,
                                  text=True, encoding='utf-8')

        accepted = submit()
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        self.assertEqual(runfiles.scan(self.run, write=True)['counts'], {'ready': 2})
        before = {path: common.sha(path) for path in self.run.rglob('*') if path.is_file()}
        for field, argument, damaged, diagnostic in (
            ('record.decisions[0].reason', 'reason', '教师???确认。', 'possible shell-encoding loss'),
            ('record.decisions[0].reason', 'reason', '教师理由æµ‹è¯•。', 'probable misdecoded UTF-8'),
            ('question', 'question_text', '原问题�', 'encoding damage'),
            ('reply', 'reply_text', '原回复???正文。', 'possible shell-encoding loss'),
            ('reply', 'reply_text', b'\xff invalid UTF-8', 'input must be UTF-8'),
            ('scope_and_replacement_note', 'note', '受损说明�', 'encoding damage'),
        ):
            with self.subTest(field=field, diagnostic=diagnostic):
                rejected = submit(**{argument: damaged})
                self.assertEqual(rejected.returncode, 2, rejected.stdout + rejected.stderr)
                self.assertIn(f'ruling.{field}: {diagnostic}', rejected.stderr)
                self.assertEqual({path: common.sha(path) for path in self.run.rglob('*') if path.is_file()}, before)
        self.assertEqual(runfiles.scan(self.run)['counts'], {'ready': 2})
