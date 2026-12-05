"""Aggregation boundaries with synthetic records and simulated visual gates."""
import unittest
from unittest.mock import patch

import aggregation
import common
import publication
import runfiles
import stewardship
from tests import test_workflow as workflow_tests


class AggregationTest(unittest.TestCase):
    setUp = workflow_tests.WorkflowTest.setUp
    start_run = workflow_tests.WorkflowTest.start_run
    accept_all = workflow_tests.WorkflowTest.accept_all
    audit = workflow_tests.WorkflowTest.audit
    review_drafts = workflow_tests.WorkflowTest.review_drafts
    review_all = workflow_tests.WorkflowTest.review_all
    closed_run = workflow_tests.WorkflowTest.closed_run
    publication_inputs = workflow_tests.WorkflowTest.publication_inputs

    def prepared(self):
        self.publication_inputs()
        # As in the existing transaction regressions, visual inspection is
        # explicitly simulated, never presented as a real QA attestation.
        with patch.object(publication, 'inspect_output', return_value={'issues': [], 'bindings': {}}):
            publication.release(self.run, write=True, transaction='synthetic-native')
        self.selection = self.root / 'selection.json'
        self.target = self.root / 'output' / 'combined'
        self.members = [{'run': common.rel(self.run), 'submission_id': self.folders[0].name}]
        self.save_selection()

    def save_selection(self):
        common.write_json(self.selection, {'schema_version': '1.0',
            'authorization_note': 'Synthetic explicit effective-version selection.',
            'members': self.members, 'output_dir': common.rel(self.target)})

    def call(self, write=False, *, report=None):
        query = {'return_value': report} if report is not None else {'side_effect': runfiles.scan}
        with patch.object(aggregation, 'ROOT', self.root), \
             patch.object(aggregation, 'query', **query), \
             patch.object(aggregation, 'select_archive', return_value=None):
            return aggregation.aggregate(self.selection, write=write)

    def test_preflight_is_read_only_then_new_delivery_has_four_tables(self):
        self.prepared()
        result = self.call()
        self.assertEqual(result['effective_submissions'], 1)
        self.assertFalse(self.target.exists())
        self.call(write=True)
        self.assertEqual(len(list(self.target.glob('*.csv'))), 4)
        self.assertEqual(len(list((self.target / '学生反馈').glob('*.pdf'))), 1)
        proof = common.read(self.target / 'delivery_provenance.json')
        common.verify_binding(proof['bindings'])
        for name, digest in proof['files'].items():
            self.assertEqual(common.sha(self.target / name), digest)
        with self.assertRaisesRegex(ValueError, 'existing aggregate'):
            self.call(write=True)

    def test_duplicate_effective_version_is_rejected(self):
        self.prepared()
        self.members.append(dict(self.members[0]))
        self.save_selection()
        with self.assertRaisesRegex(ValueError, 'duplicate selected'):
            self.call()

    def test_changed_qa_cannot_reuse_native_release(self):
        self.prepared()
        qa = self.folders[0] / 'qa.json'
        qa.write_bytes(qa.read_bytes() + b'\n')
        with self.assertRaisesRegex(ValueError, 'dependency changed'):
            self.call()

    def test_same_rubric_does_not_hide_different_general_policies(self):
        with self.assertRaisesRegex(ValueError, 'effective general policies'):
            aggregation.require_equivalence({}, {'one-rubric'}, {'deduct', 'waive'})

    def test_unrelated_pending_case_is_not_a_selected_subject_dependency(self):
        self.prepared()
        stewardship.open_policy_case(self.run, {
            'case_id': 'another', 'author_id': 'synthetic-controller', 'question_ids': ['2'],
            'affected_submission_ids': [self.folders[1].name], 'context': 'Synthetic unresolved boundary',
            'question': 'Does the omission change the score?', 'options': ['One unit', 'Zero units'],
            'evidence_paths': [common.rel(self.folders[1] / 'pages/page-0001.png')]})
        self.assertEqual(self.call()['effective_submissions'], 1)
        self.members[0]['submission_id'] = self.folders[1].name
        self.save_selection()
        with self.assertRaisesRegex(ValueError, 'closed current final'):
            self.call()

    def test_unbound_new_decision_sidecar_is_rejected(self):
        self.prepared()
        previous_report = runfiles.scan(self.run)
        common.write_json(self.folders[0] / 'lifecycle/events/unbound.event.json', {'synthetic': True})
        with self.assertRaisesRegex(ValueError, 'sidecar is not covered'):
            self.call(report=previous_report)

    def test_new_policy_during_copy_prevents_commit(self):
        self.prepared()
        original = aggregation.write_csv
        injected = False

        def changed(path, *args, **kwargs):
            nonlocal injected
            original(path, *args, **kwargs)
            if not injected:
                injected = True
                common.write_json(self.run / 'policy_cases/new-input/case.json', {'synthetic': True})

        with patch.object(aggregation, 'write_csv', side_effect=changed):
            with self.assertRaisesRegex(ValueError, 'membership changed'):
                self.call(write=True)
        self.assertFalse(self.target.exists())


if __name__ == '__main__':
    unittest.main()
