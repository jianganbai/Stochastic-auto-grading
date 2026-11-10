"""Synthetic all-table export preflight and interrupted-commit regressions."""
from copy import deepcopy
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import common
import framework
import reporting
import runfiles
import stewardship
from tests import test_workflow as workflow_tests


class ReportingTransactionTest(unittest.TestCase):
    def setUp(self):
        self.h = workflow_tests.WorkflowTest(methodName='runTest')
        self.h.setUp()
        self.addCleanup(self.h.doCleanups)
        self.h.closed_run()
        self.run = self.h.run

    def build(self):
        report = runfiles.scan(self.run)
        assignment = common.read(self.run / 'snapshot/assignment.json')
        built = reporting.build_export_details(self.run, report, assignment)
        summary, pending = [], []
        for state in report['submissions']:
            ready = state['state'] in {'ready', 'final'}
            summary.append({'submission_id': state['submission_id'], 'student_id': state.get('student_id', ''),
                'name': state.get('name', ''), 'state': state['state'],
                'confirmed_score': state.get('score') if ready else '', 'source_path': state['source_path']})
            if not ready:
                pending.append({'submission_id': state['submission_id'], 'state': state['state'],
                    'details': json.dumps(state.get('pending', state.get('error', '')), ensure_ascii=False)})
        tables = {**built['tables'], 'summary.csv': {'fields': reporting.SUMMARY_FIELDS, 'rows': summary},
                  'needs_human.csv': {'fields': reporting.PENDING_FIELDS, 'rows': pending}}
        return tables, built['bindings']

    def commit(self):
        tables, bindings = self.build()
        return reporting.commit_export(self.run, tables, bindings), tables, bindings

    def exported_bytes(self):
        paths = [self.run / 'export.current.json'] + [self.run / name for name in reporting.EXPORT_NAMES]
        return {p.name: p.read_bytes() for p in paths if p.exists()}

    def assert_version(self, result):
        directory = common.resolve(result['directory'])
        pointer = common.read(self.run / 'export.current.json')
        self.assertEqual(pointer['directory'], result['directory'])
        self.assertEqual(pointer['manifest_sha256'], common.sha(directory / 'export.manifest.json'))
        manifest = common.read(directory / 'export.manifest.json')
        common.verify_binding(manifest['files'])
        self.assertEqual(set(pointer['canonical_tables']), set(reporting.EXPORT_NAMES))
        for name in reporting.EXPORT_NAMES:
            self.assertEqual((self.run / name).read_bytes(), (directory / name).read_bytes())

    def changed_tables(self, tables):
        changed = deepcopy(tables)
        # A synthetic label edit produces another export transaction without
        # changing any score, deduction or mathematical judgment.
        changed['summary.csv']['rows'][0]['name'] = 'SYNTHETIC_REVISED_LABEL'
        return changed

    def test_build_is_read_only_and_complete_commit_is_idempotent(self):
        before = self.exported_bytes()
        tables, bindings = self.build()
        self.assertEqual(self.exported_bytes(), before)
        self.assertFalse((self.run / 'export_versions').exists())
        result = reporting.commit_export(self.run, tables, bindings)
        self.assert_version(result)
        committed = self.exported_bytes()
        repeated = reporting.commit_export(self.run, tables, bindings)
        self.assertEqual(repeated, result)
        self.assertEqual(self.exported_bytes(), committed)

    def test_same_semantic_input_with_different_mapping_order_resumes_same_version(self):
        baseline, tables, bindings = self.commit()
        reordered = {'collections': [dict(reversed(list(c.items()))) for c in bindings['collections']],
                     'files': dict(reversed(list(bindings['files'].items())))}
        reordered_tables = dict(reversed(list(tables.items())))
        result = reporting.commit_export(self.run, reordered_tables, reordered)
        self.assertEqual(result, baseline)
        self.assert_version(result)

    def test_pointer_write_interruption_resumes_committed_version(self):
        baseline, tables, bindings = self.commit()
        original_pointer = (self.run / 'export.current.json').read_bytes()
        tables = self.changed_tables(tables)
        native = reporting.write_json
        def fail_pointer(path, value, **kwargs):
            if path == self.run / 'export.current.json':
                raise OSError('synthetic pointer interruption')
            return native(path, value, **kwargs)
        with patch.object(reporting, 'write_json', side_effect=fail_pointer):
            with self.assertRaisesRegex(OSError, 'pointer interruption'):
                reporting.commit_export(self.run, tables, bindings)
        self.assertEqual((self.run / 'export.current.json').read_bytes(), original_pointer)
        self.assertEqual(common.read(self.run / 'export.current.json')['directory'], baseline['directory'])
        resumed = reporting.commit_export(self.run, tables, bindings)
        self.assert_version(resumed)

    def test_stale_plan_aborts_native_export_before_any_csv_write(self):
        baseline, _, _ = self.commit()
        before = self.exported_bytes()
        first, second = self.h.folders
        job = common.read(first / 'job.json')
        stewardship.open_policy_case(self.run, {
            'case_id': 'synthetic-pending', 'author_id': 'synthetic-controller', 'question_ids': ['2'],
            'affected_submission_ids': [job['submission_id']], 'context': 'Synthetic unresolved scoring boundary',
            'question': 'Does the synthetic omission change units?', 'options': ['One unit', 'Zero units'],
            'evidence_paths': [common.rel(first / 'pages/page-0001.png')]})
        common.write_json(second / 'feedback_plan.json', {'final_record_sha256': '0' * 64})
        with self.assertRaisesRegex(ValueError, 'stale display plan'):
            framework.export(self.run)
        self.assertEqual(self.exported_bytes(), before)
        self.assertEqual(common.read(self.run / 'export.current.json')['directory'], baseline['directory'])

    def test_staging_interruption_preserves_current_pointer_and_same_input_resumes(self):
        baseline, tables, bindings = self.commit()
        before = self.exported_bytes()
        tables = self.changed_tables(tables)
        native = reporting.write_bytes
        def fail_middle(path, data, **kwargs):
            if path.parent.name.startswith('.staging-') and path.name == 'findings_detail.csv':
                raise OSError('synthetic staging interruption')
            return native(path, data, **kwargs)
        with patch.object(reporting, 'write_bytes', side_effect=fail_middle):
            with self.assertRaisesRegex(OSError, 'synthetic staging interruption'):
                reporting.commit_export(self.run, tables, bindings)
        self.assertEqual(self.exported_bytes(), before)
        self.assertEqual(common.read(self.run / 'export.current.json')['directory'], baseline['directory'])
        self.assertTrue(any((self.run / 'export_versions').glob('.staging-*')))
        resumed = reporting.commit_export(self.run, tables, bindings)
        self.assertNotEqual(resumed['directory'], baseline['directory'])
        self.assert_version(resumed)

    def test_changed_input_refuses_interrupted_transaction(self):
        baseline, tables, bindings = self.commit()
        before = self.exported_bytes()
        tables = self.changed_tables(tables)
        native = reporting.write_bytes
        def fail_middle(path, data, **kwargs):
            if path.parent.name.startswith('.staging-') and path.name == 'needs_human.csv':
                raise OSError('synthetic interruption')
            return native(path, data, **kwargs)
        with patch.object(reporting, 'write_bytes', side_effect=fail_middle):
            with self.assertRaises(OSError):
                reporting.commit_export(self.run, tables, bindings)
        source = common.resolve(common.read(self.h.folders[0] / 'job.json')['source']['path'])
        source.write_bytes(source.read_bytes() + b'\nsynthetic changed input\n')
        with self.assertRaisesRegex(ValueError, 'dependency changed'):
            reporting.commit_export(self.run, tables, bindings)
        self.assertEqual(self.exported_bytes(), before)
        self.assertEqual(common.read(self.run / 'export.current.json')['directory'], baseline['directory'])

    def test_new_input_file_is_not_hidden_by_unchanged_existing_hashes(self):
        self.commit()
        before = self.exported_bytes()
        tables, bindings = self.build()
        catalog = self.run / 'policy_cases/catalog/new-case.json'
        common.write_json(catalog, {'synthetic': 'partial new policy registration'})
        with self.assertRaisesRegex(ValueError, 'collection changed'):
            reporting.commit_export(self.run, tables, bindings)
        self.assertEqual(self.exported_bytes(), before)

    def test_runtime_bindings_use_exact_archive_not_newly_edited_logical_source(self):
        report = runfiles.scan(self.run)
        source = self.h.root / '判卷工具/student_feedback.py'
        source.write_bytes(source.read_bytes() + b'\n# synthetic next framework revision\n')
        assignment = common.read(self.run / 'snapshot/assignment.json')
        built = reporting.build_export_details(self.run, report, assignment)
        self.assertNotIn('判卷工具/student_feedback.py', built['bindings']['files'])
        archives = [p for p in built['bindings']['files'] if p.endswith('.zip')]
        self.assertEqual(len(archives), 1)
        tables = {**built['tables'], 'summary.csv': {'fields': reporting.SUMMARY_FIELDS,
            'rows': [{'submission_id': s['submission_id'], 'student_id': s['student_id'], 'name': s['name'],
                      'state': s['state'], 'confirmed_score': s['score'], 'source_path': s['source_path']}
                     for s in report['submissions']]},
            'needs_human.csv': {'fields': reporting.PENDING_FIELDS, 'rows': []}}
        result = reporting.commit_export(self.run, tables, built['bindings'])
        self.assert_version(result)

    def test_changed_runtime_archive_is_rejected_before_csv_creation(self):
        tables, bindings = self.build()
        archive = common.resolve(next(p for p in bindings['files'] if p.endswith('.zip')))
        archive.write_bytes(archive.read_bytes() + b'synthetic corrupt archive')
        with self.assertRaisesRegex(ValueError, 'dependency changed'):
            reporting.commit_export(self.run, tables, bindings)
        self.assertFalse((self.run / 'export.current.json').exists())
        self.assertTrue(all(not (self.run / name).exists() for name in reporting.EXPORT_NAMES))

    def test_missing_source_restored_during_export_changes_the_input_set(self):
        self.commit()
        before = self.exported_bytes()
        source = common.resolve(common.read(self.h.folders[0] / 'job.json')['source']['path'])
        original = source.read_bytes()
        source.unlink()
        tables, bindings = self.build()
        source.write_bytes(original)
        with self.assertRaisesRegex(ValueError, 'collection changed'):
            reporting.commit_export(self.run, tables, bindings)
        self.assertEqual(self.exported_bytes(), before)

    def test_mirror_interruption_keeps_canonical_old_version_and_resumes(self):
        baseline, tables, bindings = self.commit()
        old_pointer = (self.run / 'export.current.json').read_bytes()
        old_directory = common.resolve(baseline['directory'])
        old_files = {name: (old_directory / name).read_bytes() for name in reporting.EXPORT_NAMES}
        tables = self.changed_tables(tables)
        native = reporting.write_bytes
        def fail_after_mirror(path, data, **kwargs):
            native(path, data, **kwargs)
            if path == self.run / 'summary.csv':
                raise OSError('synthetic interruption after one compatibility mirror')
        with patch.object(reporting, 'write_bytes', side_effect=fail_after_mirror):
            with self.assertRaisesRegex(OSError, 'compatibility mirror'):
                reporting.commit_export(self.run, tables, bindings)
        self.assertEqual((self.run / 'export.current.json').read_bytes(), old_pointer)
        self.assertEqual({name: (old_directory / name).read_bytes() for name in reporting.EXPORT_NAMES}, old_files)
        resumed = reporting.commit_export(self.run, tables, bindings)
        self.assert_version(resumed)

    def test_input_changed_during_writes_cannot_switch_pointer(self):
        self.commit()
        before = self.exported_bytes()
        tables, bindings = self.build()
        tables = self.changed_tables(tables)
        native = reporting._verify_inputs
        calls = 0
        def change_after_stage(current):
            nonlocal calls
            calls += 1
            native(current)
            if calls == 2:
                source = common.resolve(common.read(self.h.folders[0] / 'job.json')['source']['path'])
                source.write_bytes(source.read_bytes() + b'\nsynthetic concurrent change\n')
        with patch.object(reporting, '_verify_inputs', side_effect=change_after_stage):
            with self.assertRaisesRegex(ValueError, 'dependency changed'):
                reporting.commit_export(self.run, tables, bindings)
        self.assertEqual(self.exported_bytes(), before)


if __name__ == '__main__':
    unittest.main()
