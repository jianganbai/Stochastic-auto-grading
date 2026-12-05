"""Targeted maintenance regressions; synthetic data only."""
from copy import deepcopy
import csv
import importlib.metadata
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import common
import configuration
import framework
import frozen_runtime
import output_tools
import record_helpers
import records
import reporting
import runfiles
import stewardship
from test_records import fixture, finding, review
from tests import test_workflow as workflow_tests


class PureUpgradeTest(unittest.TestCase):
    def test_fact_statistics_keep_zero_and_exclude_rejected(self):
        config, initial = fixture()
        initial['questions'][0]['findings'] = [finding('a', 'same', 0), finding('b', 'same', 0), finding('c', 'other', 1)]
        rev = review(initial)
        rev['finding_decisions'][-1]['decision'] = 'rejected'
        final = records.finalize_record(initial, [rev], None, config)
        details, stats = reporting.detail_tables([(final, None)], config)
        self.assertEqual(len(details), 2)
        self.assertTrue(all(row['applied_points'] == '0.0' for row in details))
        self.assertEqual(stats[0]['error_occurrences'], 2)
        self.assertEqual(stats[0]['causal_roots'], 1)
        self.assertEqual(stats[0]['submissions_with_deductions'], 0)

    def test_edited_mapping_cannot_claim_authorized_increase(self):
        config, initial = fixture()
        initial['questions'][0]['findings'] = [finding('a', 'root', 1)]
        final = records.finalize_record(initial, [review(initial)], None, config)
        final['questions'][0]['findings'][0]['applied_units'] = 2
        final['questions'][0]['final_units'] = 2
        final['release'].update(score='9.0', deduction_units=2)
        report = output_tools.consistency_summary([final], config)
        self.assertTrue(any(i['code'] == 'applied_above_proposal' for i in report['issues']))

    def test_doctor_reports_missing_import_without_crashing(self):
        with patch.dict(sys.modules, {'pymupdf': None}):
            result = configuration.doctor()
        self.assertFalse(result['required_python_ok'])
        self.assertIn('pymupdf', result['missing_packages'])
        self.assertFalse(result['feedback_tool_available'])
        self.assertEqual(result['install_command'][0], sys.executable)


class RuntimeUpgradeTest(unittest.TestCase):
    setUp = workflow_tests.WorkflowTest.setUp
    start_run = workflow_tests.WorkflowTest.start_run
    accept_all = workflow_tests.WorkflowTest.accept_all
    audit = workflow_tests.WorkflowTest.audit
    review_drafts = workflow_tests.WorkflowTest.review_drafts
    review_all = workflow_tests.WorkflowTest.review_all
    closed_run = workflow_tests.WorkflowTest.closed_run

    def test_default_helper_writes_draft_not_formal_initial(self):
        job = common.read(self.folders[0] / 'job.json')
        _, initial = fixture()
        initial['questions'] = initial['questions'][:2]
        initial['reading']['regions'] = initial['reading']['regions'][:2]
        with patch.object(record_helpers, 'ROOT', self.root):
            path = record_helpers.save_initial(job, initial['agent_id'], identity=initial['identity'],
                pages_viewed=[1, 2], images_viewed=initial['reading']['images_viewed'],
                regions=initial['reading']['regions'], questions=initial['questions'])
        self.assertEqual(path.name, 'initial.draft.json')
        self.assertTrue(path.is_file())
        self.assertFalse((self.folders[0] / 'initial.json').exists())

    def test_native_export_includes_facts_and_question_statistics(self):
        self.closed_run()
        result = framework.export(self.run)
        self.assertEqual(result['confirmed_submissions'], 2)
        self.assertEqual(result['error_occurrences'], 0)
        for name in ('summary.csv', 'needs_human.csv', 'findings_detail.csv', 'question_statistics.csv'):
            self.assertTrue((self.run / name).is_file())
        with (self.run / 'question_statistics.csv').open(encoding='utf-8-sig', newline='') as stream:
            rows = list(csv.DictReader(stream))
        self.assertTrue(all(row['confirmed_submissions'] == '2' for row in rows))

    def test_pending_human_case_removes_only_affected_confirmed_score(self):
        self.closed_run()
        job = common.read(self.folders[0] / 'job.json')
        stewardship.open_policy_case(self.run, {
            'case_id': 'synthetic-border', 'author_id': 'synthetic-controller',
            'question_ids': ['2'], 'affected_submission_ids': [job['submission_id']],
            'context': 'Synthetic scoring ambiguity after an otherwise closed run.',
            'question': 'Should the synthetic omitted condition deduct one unit?',
            'options': ['One unit under the existing substantive rule.', 'Zero units under an explicitly authorized exception.'],
            'evidence_paths': [common.rel(self.folders[0] / 'pages/page-0001.png')],
        })
        report = runfiles.scan(self.run)
        affected = next(s for s in report['submissions'] if s['submission_id'] == job['submission_id'])
        self.assertEqual(affected['state'], 'needs_human')
        self.assertNotIn('score', affected)
        self.assertEqual(report['counts'], {'needs_human': 1, 'ready': 1})
        result = framework.export(self.run)
        self.assertEqual(result['pending'], 1)
        with (self.run / 'summary.csv').open(encoding='utf-8-sig', newline='') as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(next(r for r in rows if r['submission_id'] == job['submission_id'])['confirmed_score'], '')

    def test_changed_code_replays_exact_archive_without_resigning_run(self):
        self.closed_run()
        manifest = self.run / 'snapshot_manifest.json'
        before = manifest.read_bytes()
        source = self.root / '判卷工具/student_feedback.py'
        source.write_bytes(source.read_bytes() + b'\n# synthetic code upgrade\n')
        archive = frozen_runtime.select_archive(self.run, root=self.root)
        self.assertTrue(archive.is_file())
        command = [sys.executable, '-B', '-X', 'utf8', str(self.root / '判卷工具/framework.py'), 'check', '--run', str(self.run)]
        result = subprocess.run(command, cwd=self.root, capture_output=True, text=True, encoding='utf-8')
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report['counts'], {'ready': 2})
        self.assertIn('exact archived runtime', result.stderr)
        self.assertEqual(manifest.read_bytes(), before)

    def test_changed_archive_is_not_a_code_hash_bypass(self):
        source = self.root / '判卷工具/student_feedback.py'
        source.write_bytes(source.read_bytes() + b'\n# synthetic upgrade\n')
        archive = frozen_runtime.select_archive(self.run, root=self.root)
        archive.write_bytes(archive.read_bytes() + b'changed')
        with self.assertRaisesRegex(ValueError, 'archive changed'):
            frozen_runtime.select_archive(self.run, root=self.root)

    def test_release_code_bindings_validate_against_executed_archive(self):
        manifest = common.read(self.run / 'snapshot_manifest.json')
        name = '判卷工具/student_feedback.py'
        expected = manifest['code_hashes'][name]
        source = self.root / name
        source.write_bytes(source.read_bytes() + b'\n# synthetic later runtime\n')
        physical = frozen_runtime.verify_for_run(self.run, {name: expected}, root=self.root)
        self.assertNotIn(name, physical)
        self.assertTrue(any(p.endswith('.zip') for p in physical))
        common.verify_binding(physical)
        with self.assertRaisesRegex(ValueError, 'code binding mismatch'):
            frozen_runtime.verify_for_run(self.run, {name: '0' * 64}, root=self.root)

    def test_direct_legacy_cli_dispatch_rejects_unrecognized_decisions(self):
        manifest_path = self.run / 'snapshot_manifest.json'
        manifest = common.read(manifest_path)
        manifest['code_hashes'].pop('判卷工具/lifecycle.py')
        manifest['code_hashes'].pop('判卷工具/stewardship.py')
        common.write_json(manifest_path, manifest)
        common.write_json(self.folders[0] / 'lifecycle/events/new-decision.event.json', {'synthetic': True})
        for action in ('check', 'finalize', 'release'):
            with self.subTest(action=action), self.assertRaisesRegex(ValueError, 'cannot interpret new decision'):
                frozen_runtime.maybe_dispatch([action, '--run', str(self.run)])

    def test_missing_cli_path_value_is_left_for_argparse(self):
        self.assertIsNone(frozen_runtime.run_argument(['check', '--run']))


if __name__ == '__main__':
    unittest.main()
