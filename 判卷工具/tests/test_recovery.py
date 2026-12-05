"""Read-only recovery states with anonymous files and mocked native QA.

Opaque PDF/image bytes and visual signatures are synthetic test declarations,
never real rendering, mathematical review or visual acceptance claims.
"""
from contextlib import ExitStack
from copy import deepcopy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import common
import recovery

LEGACY_QA = recovery.native_qa
NATIVE_MATHEMATICS = recovery._mathematics


class _Session:
    def __init__(self):
        self.verifications = 0

    def verify(self):
        self.verifications += 1


class RecoveryTest(unittest.TestCase):
    def setUp(self):
        (common.ROOT / 'tmp').mkdir(exist_ok=True)
        temporary = tempfile.TemporaryDirectory(dir=common.ROOT / 'tmp')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.run = self.root / '批阅运行/synthetic-recovery/run-one'
        self.run.mkdir(parents=True)
        self.ids = ['s-one', 's-two']
        self.folders = {sid: self.run / 'submissions' / sid for sid in self.ids}
        common.write_json(self.run / 'snapshot_manifest.json', {'code_hashes': {}})
        common.write_json(self.run / 'snapshot/assignment.json', {'assignment_id': 'synthetic-recovery'})
        common.write_json(self.run / 'run_scope.json', {'phase': 'production'})
        self.math = {'counts': {'ready': 2}, 'submissions': [
            {'submission_id': sid, 'source_path': 'synthetic/' + sid, 'state': 'ready', 'score': '10.0'}
            for sid in self.ids]}
        for sid, folder in self.folders.items():
            common.write_json(folder / 'final.json', {'submission_id': sid, 'release': {'state': 'ready', 'score': '10.0'}})
            common.write_json(folder / 'final_dependencies.json',
                              {'final_sha256': common.sha(folder / 'final.json'), 'bindings': {}})
            common.write_json(folder / 'feedback_plan.json', {'final_record_sha256': common.sha(folder / 'final.json')})
            common.write_json(folder / 'feedback_layout.json', {'findings': []})
            (folder / 'feedback.pdf').write_bytes(b'SYNTHETIC opaque PDF ' + sid.encode())
            image = folder / 'feedback_preview/page-0001.png'
            image.parent.mkdir()
            image.write_bytes(b'SYNTHETIC opaque preview ' + sid.encode())
        self.session = _Session()
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(common, 'ROOT', self.root))
        self.stack.enter_context(patch.object(recovery, 'ROOT', self.root))
        self.archive_mock = self.stack.enter_context(patch.object(recovery, 'select_archive', return_value=None))
        self.math_mock = self.stack.enter_context(patch.object(recovery, '_mathematics', side_effect=lambda *_: deepcopy(self.math)))
        self.session_mock = self.stack.enter_context(patch.object(recovery, '_new_session', return_value=self.session))
        self.qa_mock = self.stack.enter_context(patch.object(recovery, 'native_qa', side_effect=self.mechanical))

    def mechanical(self, run, folder, **kwargs):
        names = ('final.json', 'final_dependencies.json', 'feedback.pdf', 'feedback_plan.json',
                 'feedback_layout.json', 'feedback_preview/page-0001.png')
        return {'issues': [], 'bindings': common.binding([folder / name for name in names])}

    def signed(self, sid, *, status='passed', issues=None):
        folder = self.folders[sid]
        value = {'status': status, 'issues': issues or [], 'all_pages_actually_viewed': True,
                 'bindings': self.mechanical(self.run, folder)['bindings']}
        common.write_json(folder / 'qa.json', value)

    def release(self, sids=None):
        sids = self.ids if sids is None else sids
        parent = self.root / 'output/synthetic-recovery/run-one/production'
        directory = parent / 'release-test'
        directory.mkdir(parents=True)
        students, bound, files = [], {}, {}
        for sid in sids:
            folder = self.folders[sid]
            source = folder / 'feedback.pdf'
            filename = sid + '.pdf'
            copy = directory / filename
            copy.write_bytes(source.read_bytes())
            files[common.rel(copy)] = common.sha(copy)
            qa = common.read(folder / 'qa.json')
            bound.update(qa['bindings'])
            bound[common.rel(folder / 'qa.json')] = common.sha(folder / 'qa.json')
            students.append({'submission_id': sid, 'filename': filename, 'sha256': common.sha(source),
                             'score': '10.0', 'source_pdf': common.rel(source)})
        common.write_json(directory / 'release.json', {'state': 'local_delivery_checked',
            'plan': {'run': common.rel(self.run), 'phase': 'production', 'bindings': bound,
                     'students': students, 'transaction': 'release-test'}, 'files': files})
        common.write_json(parent / 'current.json', {'directory': common.rel(directory), 'phase': 'production',
            'transaction': 'release-test', 'release_sha256': common.sha(directory / 'release.json')})
        return directory

    def files(self):
        return {p.relative_to(self.root).as_posix(): p.read_bytes() for p in self.root.rglob('*') if p.is_file()}

    def states(self, report):
        return {row['submission_id']: row for row in report['submissions']}

    def support_new_sidecars(self):
        common.write_json(self.run / 'snapshot_manifest.json', {'code_hashes': {
            '判卷工具/lifecycle.py': '0' * 64, '判卷工具/stewardship.py': '0' * 64}})

    def test_missing_render_and_missing_visual_qa_are_distinct_and_read_only(self):
        (self.folders['s-one'] / 'feedback.pdf').unlink()
        before = self.files()
        result = recovery.inspect_run(self.run)
        states = self.states(result)
        self.assertEqual(states['s-one']['output_state'], 'render_needed')
        self.assertEqual(states['s-two']['output_state'], 'qa_needed')
        self.assertEqual(result['state'], 'needs_work')
        self.assertEqual(result['mathematics']['counts'], {'ready': 2})
        self.assertTrue(result['read_only'])
        self.assertEqual(before, self.files())

    def test_current_run_reuses_one_validation_session(self):
        result = recovery.inspect_run(self.run)
        self.session_mock.assert_called_once_with(self.run)
        self.assertEqual(self.session.verifications, 1)
        self.assertEqual(result['output_counts'], {'qa_needed': 2})
        self.assertTrue(all(call.kwargs['session'] is self.session for call in self.qa_mock.call_args_list))

    def test_failed_visual_qa_does_not_hide_other_subject(self):
        self.signed('s-one', status='failed', issues=['Synthetic clipped formula'])
        states = self.states(recovery.inspect_run(self.run))
        self.assertEqual(states['s-one']['output_state'], 'qa_failed')
        self.assertEqual(states['s-one']['issues'], ['Synthetic clipped formula'])
        self.assertEqual(states['s-two']['output_state'], 'qa_needed')

    def test_changed_pdf_makes_qa_stale_without_resigning(self):
        self.signed('s-one')
        qa = self.folders['s-one'] / 'qa.json'
        before = qa.read_bytes()
        (self.folders['s-one'] / 'feedback.pdf').write_bytes(b'changed synthetic output')
        states = self.states(recovery.inspect_run(self.run))
        self.assertEqual(states['s-one']['output_state'], 'stale')
        self.assertEqual(states['s-one']['stage'], 'qa')
        self.assertEqual(qa.read_bytes(), before)

    def test_qa_passed_is_not_delivered(self):
        for sid in self.ids:
            self.signed(sid)
        result = recovery.inspect_run(self.run)
        self.assertEqual(result['output_counts'], {'release_needed': 2})
        self.assertEqual(result['state'], 'needs_work')

    def test_current_matching_native_release_is_delivered_read_only(self):
        for sid in self.ids:
            self.signed(sid)
        self.release()
        before = self.files()
        result = recovery.inspect_run(self.run)
        self.assertEqual(result['state'], 'complete')
        self.assertEqual(result['output_counts'], {'delivered': 2})
        self.assertEqual(result['global_errors'], [])
        self.assertEqual(before, self.files())

    def test_broken_native_copy_is_stale_release(self):
        for sid in self.ids:
            self.signed(sid)
        directory = self.release()
        (directory / 's-one.pdf').write_bytes(b'corrupt synthetic copy')
        result = recovery.inspect_run(self.run)
        self.assertEqual(self.states(result)['s-one']['output_state'], 'stale')
        self.assertEqual(self.states(result)['s-one']['stage'], 'release')
        self.assertEqual(result['global_errors'][0]['stage'], 'release')

    def test_shared_rule_error_is_an_explicit_global_error(self):
        self.math_mock.side_effect = ValueError('synthetic shared grading spec changed')
        before = self.files()
        result = recovery.inspect_run(self.run)
        self.assertEqual(result['state'], 'global_error')
        self.assertTrue(result['global_errors'][0]['fatal'])
        self.assertEqual(result['submissions'], [])
        self.qa_mock.assert_not_called()
        self.assertEqual(before, self.files())

    def test_mathematical_pending_keeps_existing_output_stale(self):
        self.math['submissions'][0]['state'] = 'needs_human'
        result = recovery.inspect_run(self.run)
        state = self.states(result)['s-one']
        self.assertEqual(state['mathematical_state'], 'needs_human')
        self.assertEqual(state['output_state'], 'stale')
        self.assertEqual(state['stage'], 'mathematics')
        self.assertEqual(self.states(result)['s-two']['output_state'], 'qa_needed')

    def test_legacy_inspection_uses_exact_read_only_check_and_qa_paths(self):
        archive = self.root / 'runtime.zip'
        archive.write_bytes(b'synthetic runtime bytes')
        archive.with_suffix('.json').write_text('{}', encoding='utf-8')
        self.archive_mock.return_value = archive
        result = recovery.inspect_run(self.run)
        self.assertEqual(result['runtime'], 'archived')
        self.session_mock.assert_not_called()
        self.assertTrue(all(call.kwargs['archived'] is True for call in self.qa_mock.call_args_list))
        with patch.object(recovery, 'query', return_value=self.math) as query:
            answer = NATIVE_MATHEMATICS(self.run, True)
            self.assertEqual(answer, self.math)
            query.assert_called_once_with(self.run, 'check')

    def test_legacy_qa_subprocess_never_attests_or_writes(self):
        response = SimpleNamespace(returncode=0, stdout=json.dumps({'issues': [], 'bindings': {}}), stderr='')
        with patch.object(recovery.subprocess, 'run', return_value=response) as process:
            LEGACY_QA(self.run, self.folders['s-one'], archived=True)
        argv = process.call_args.args[0]
        self.assertIn('qa', argv)
        self.assertIn('--folder', argv)
        self.assertNotIn('--attest-all-pages-viewed', argv)
        self.assertNotIn('--write', argv)

    def test_legacy_cannot_silently_ignore_new_supplemental_decision(self):
        path = self.folders['s-one'] / 'reviews/new.supplemental.json'
        common.write_json(path, {'synthetic': True})
        result = recovery.inspect_run(self.run)
        self.assertEqual(result['state'], 'global_error')
        self.assertIn('cannot interpret new decision sidecars', result['global_errors'][0]['error'])
        self.math_mock.assert_not_called()

    def test_new_decision_must_be_in_current_final_dependencies(self):
        self.support_new_sidecars()
        path = self.folders['s-one'] / 'reviews/new.supplemental.json'
        common.write_json(path, {'synthetic': True})
        states = self.states(recovery.inspect_run(self.run))
        self.assertEqual(states['s-one']['output_state'], 'stale')
        self.assertEqual(states['s-one']['stage'], 'mathematics')
        self.assertEqual(states['s-two']['output_state'], 'qa_needed')

    def test_draft_added_during_report_does_not_invalidate_delivery(self):
        for sid in self.ids:
            self.signed(sid)
        self.release()
        draft = self.run / 'policy_cases/not-registered/scoring.draft.json'

        def changed(run, folder, **kwargs):
            common.write_json(draft, {'synthetic': 'working notes'})
            return self.mechanical(run, folder, **kwargs)

        self.qa_mock.side_effect = changed
        before = self.files()
        result = recovery.inspect_run(self.run)
        self.assertEqual(result['state'], 'complete')
        self.assertEqual(result['output_counts'], {'delivered': 2})
        self.assertEqual({name: contents for name, contents in self.files().items()
                          if name != draft.relative_to(self.root).as_posix()}, before)

    def test_unrelated_pending_policy_does_not_stale_another_subject(self):
        self.support_new_sidecars()
        path = self.run / 'policy_cases/case-one/case.json'
        common.write_json(path, {'synthetic': True})
        policies = {'pending': [{'case_id': 'case-one', 'affected_submission_ids': ['s-one']}],
                    'patterns': [], 'bindings': common.binding([path])}
        self.math['submissions'][0]['state'] = 'needs_human'
        with patch.object(recovery, '_policy_report', return_value=policies):
            states = self.states(recovery.inspect_run(self.run))
        self.assertEqual(states['s-one']['stage'], 'mathematics')
        self.assertEqual(states['s-two']['output_state'], 'qa_needed')

    def test_input_added_during_report_invalidates_completion_claim(self):
        calls = 0
        def changed(run, folder, **kwargs):
            nonlocal calls
            calls += 1
            answer = self.mechanical(run, folder, **kwargs)
            if calls == 1:
                # Simulates a separate writer racing the read-only inspection.
                common.write_json(self.run / 'policy_cases/new/case.json', {'synthetic': True})
            return answer
        self.qa_mock.side_effect = changed
        result = recovery.inspect_run(self.run)
        self.assertEqual(result['state'], 'global_error')
        self.assertEqual(result['output_counts'], {'stale': 2})
        self.assertEqual(result['global_errors'][-1]['stage'], 'inputs_changed')


if __name__ == '__main__':
    unittest.main()
