"""Synthetic native intake and delivery regressions for supplementary submissions."""
from contextlib import ExitStack, redirect_stdout
import csv
import io
import json
import unittest
from unittest.mock import patch

import pymupdf as pdf

import aggregation
import common
import framework
import frozen_runtime
import publication
import runfiles
import stewardship
import supplements
from tests import test_workflow as workflow_tests


class SupplementTest(unittest.TestCase):
    setUp = workflow_tests.WorkflowTest.setUp
    start_run = workflow_tests.WorkflowTest.start_run
    audit = workflow_tests.WorkflowTest.audit
    review_drafts = workflow_tests.WorkflowTest.review_drafts
    review_all = workflow_tests.WorkflowTest.review_all
    files = workflow_tests.WorkflowTest.files

    def cli(self, *args):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(framework.main([str(arg) for arg in args]), 0)
        return json.loads(output.getvalue())

    def isolated_root(self):
        patches = ExitStack()
        self.addCleanup(patches.close)
        for module in (framework, supplements, aggregation, frozen_runtime):
            patches.enter_context(patch.object(module, 'ROOT', self.root))

    def open_policy(self, case_id, *, general):
        question = self.root / (case_id + '-question.txt')
        reply = self.root / (case_id + '-reply.txt')
        question.write_text('Does the synthetic omission require one unit?', encoding='utf-8')
        reply.write_text('Synthetic fixture response. Apply the stated boundary.', encoding='utf-8')
        case = {'case_id': case_id, 'author_id': 'synthetic-controller', 'question_ids': ['2'],
                'affected_submission_ids': [self.folders[0].name], 'context': 'Synthetic case context',
                'question': question.read_text(encoding='utf-8'), 'options': ['One unit', 'Zero units'],
                'evidence_paths': [common.rel(self.folders[0] / 'pages/page-0001.png')]}
        resolution = {'resolution_id': 'first', 'case_id': case_id, 'author_id': 'synthetic-controller',
                      'scope_kind': 'general' if general else 'case', 'applicability': 'A missing premise',
                      'outcome': 'One unit when the premise is required', 'deduction_units': 1,
                      'paired_examples': {
                          'deduct': {'facts': 'Required premise absent', 'reason': 'The step needs it', 'deduction_units': 1},
                          'no_deduct': {'facts': 'Premise established', 'reason': 'The step is justified', 'deduction_units': 0}},
                      'supersedes': None}
        if general:
            resolution.update(generalization_authorized=True, anonymized=True, blind_safe=True)
        stewardship.open_policy_case(self.run, case)
        stewardship.resolve_policy_case(self.run, resolution, question, reply)

    def native_release(self, identifiers, transaction):
        next_student = iter(identifiers)
        fixture = workflow_tests.fixture

        def identified_submission():
            config, initial = fixture()
            identifier = next(next_student)
            initial['identity'].update(student_id=identifier, name='Synthetic ' + identifier)
            return config, initial

        with patch.object(workflow_tests, 'fixture', side_effect=identified_submission):
            workflow_tests.WorkflowTest.accept_all(self)
        runfiles.select_clean(self.run)
        self.review_all()
        self.assertEqual(runfiles.scan(self.run, write=True)['counts'], {'ready': len(identifiers)})
        # Native release reads real accepted stages and checked PDF byte hashes.
        # Only the visual inspection prerequisite is simulated here.
        for folder in self.folders:
            source = common.resolve(common.read(folder / 'job.json')['source']['path'])
            (folder / 'feedback.pdf').write_bytes(source.read_bytes())
            common.write_json(folder / 'qa.json', {'status': 'passed', 'all_pages_actually_viewed': True,
                                                  'issues': [], 'bindings': {}})
        with patch.object(publication, 'inspect_output', return_value={'issues': [], 'bindings': {}}):
            return common.resolve(publication.release(self.run, write=True, transaction=transaction,
                                                     progress=lambda _: None)['directory'])

    def create_pdf(self, filename, content='Synthetic supplementary response'):
        source = self.root / '作业' / filename
        with pdf.open() as document:
            for page_no in (1, 2):
                document.new_page().insert_text((40, 40), f'{content} / {page_no}')
            document.save(source)
        return source

    def initialize(self, base, sources, name='supplement', replacements=None):
        scope_path = self.root / (name + '-scope.json')
        scope = common.read(self.root / 'scope.json')
        scope['selection'] = {'kind': 'allowlist', 'files': [common.rel(p) for p in sources]}
        common.write_json(scope_path, scope)
        target = self.run.parent / name
        args = ['init-supplement', '--base', base, '--spec', self.root / 'spec.json',
                '--scope', scope_path, '--environment', self.root / 'environment.json', '--run', target]
        if replacements is not None:
            replacement_path = self.root / (name + '-replacements.json')
            common.write_json(replacement_path, replacements)
            args.extend(['--replacements', replacement_path])
        return target, self.cli(*args)

    def switch_to(self, target):
        self.run, self.ctx, entries = runfiles.load_run(target)
        self.folders = [common.resolve(entry['output_dir']) for entry in entries]
        for folder in self.folders:
            runfiles.prepare(folder / 'job.json')
        return entries

    def test_native_base_supplement_and_combined_delivery(self):
        self.isolated_root()
        self.open_policy('general-rule', general=True)
        self.open_policy('individual-only', general=False)
        base = self.native_release(['SYNTHETIC_1', 'SYNTHETIC_2'], 'baseline')
        base_manifest = (base / 'release.json').read_bytes()
        source = self.create_pdf('approved-supplement.pdf')
        self.create_pdf('unselected-supplement.pdf', 'Synthetic unselected response')
        target, initialized = self.initialize(base, [source])
        entries = self.switch_to(target)
        self.assertEqual(initialized['submissions'], 1)
        self.assertEqual([entry['source_path'] for entry in entries], [common.rel(source)])
        self.assertEqual(common.read(target / 'snapshot/supplement.json')['base_sha256'],
                         common.sha(base / 'release.json'))
        inherited = common.read(target / 'snapshot/inherited-general-policy.json')
        self.assertEqual([(p['case_id'], p['scope_kind'], p['affected_submission_ids']) for p in inherited['patterns']],
                         [('general-rule', 'general', [])])
        self.assertTrue(inherited['bindings'])
        common.verify_binding(inherited['bindings'])
        status = self.cli('policy-status', '--run', target)
        self.assertIn(common.rel(target / 'snapshot/inherited-general-policy.json'), status['global_bindings'])
        self.native_release(['SYNTHETIC_3'], 'native-supplement')
        argv = ['merge-supplement', '--run', target, '--transaction', 'combined-first']

        before = self.files()
        self.assertEqual(self.cli(*argv)['effective_submissions'], 3)
        self.assertEqual(self.files(), before)
        merged = self.cli(*argv, '--write')
        directory = common.resolve(merged['output_dir'])
        proof = common.read(directory / 'delivery_provenance.json')
        pointer = common.read(common.resolve(merged['pointer']))
        self.assertEqual(pointer['manifest_sha256'], common.sha(directory / 'delivery_provenance.json'))
        self.assertEqual(len(proof['members']), 3)
        self.assertEqual({member['run'] for member in proof['members']}, {common.rel(target), inherited['source_run']})
        with (directory / 'summary.csv').open(encoding='utf-8-sig', newline='') as stream:
            self.assertEqual({row['student_id'] for row in csv.DictReader(stream)},
                             {'SYNTHETIC_1', 'SYNTHETIC_2', 'SYNTHETIC_3'})
        self.assertEqual(len(list((directory / '学生反馈').glob('*.pdf'))), 3)
        self.assertEqual((base / 'release.json').read_bytes(), base_manifest)
        self.assertEqual(self.cli(*argv, '--write'), merged)

        original_combined = (directory / 'delivery_provenance.json').read_bytes()
        next_source = self.create_pdf('second-batch.pdf', 'Synthetic second batch only')
        next_run, _ = self.initialize(directory, [next_source], 'second-supplement')
        self.switch_to(next_run)
        next_policy = common.read(next_run / 'snapshot/inherited-general-policy.json')
        self.assertEqual(next_policy['patterns'], inherited['patterns'])
        self.assertTrue(set(inherited['bindings'].values()) <= set(next_policy['bindings'].values()))
        self.native_release(['SYNTHETIC_4'], 'next-native-release')
        advanced = self.cli('merge-supplement', '--run', next_run, '--transaction', 'combined-second', '--write')
        self.assertEqual(advanced['effective_submissions'], 4)
        self.assertEqual(common.read(common.resolve(advanced['pointer']))['transaction'], 'combined-second')
        self.assertEqual((directory / 'delivery_provenance.json').read_bytes(), original_combined)

    def test_source_path_and_pdf_digest_duplicates_fail_intake(self):
        self.isolated_root()
        base = self.native_release(['SYNTHETIC_1', 'SYNTHETIC_2'], 'baseline')
        original = common.resolve(common.read(self.folders[0] / 'job.json')['source']['path'])
        duplicate = self.root / '作业/renamed-original.pdf'
        duplicate.write_bytes(original.read_bytes())
        for name, source in [('reused-path', original), ('reused-digest', duplicate)]:
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'existing source path or PDF digest'):
                self.initialize(base, [source], name)
            self.assertFalse((self.run.parent / name).exists())

    def test_existing_student_requires_one_explicit_replacement(self):
        self.isolated_root()
        base = self.native_release(['SYNTHETIC_1', 'SYNTHETIC_2'], 'baseline')
        first_id, second_id = (folder.name for folder in self.folders)
        source = self.create_pdf('replacement.pdf', 'Synthetic replacement response')
        duplicate, _ = self.initialize(base, [source], 'without-replacement')
        replacement, _ = self.initialize(base, [source], 'with-replacement',
                                         {common.rel(source): first_id})

        self.switch_to(duplicate)
        self.native_release(['SYNTHETIC_1'], 'duplicate-release')
        with self.assertRaisesRegex(ValueError, 'repeats a known student; authorize a specific replacement'):
            self.cli('merge-supplement', '--run', duplicate, '--transaction', 'invalid-combination')

        self.switch_to(replacement)
        self.native_release(['SYNTHETIC_1'], 'replacement-release')
        merged = self.cli('merge-supplement', '--run', replacement, '--transaction', 'replacement-combination', '--write')
        proof = common.read(common.resolve(merged['output_dir']) / 'delivery_provenance.json')
        self.assertEqual({member['submission_id'] for member in proof['members']},
                         {second_id, self.folders[0].name})
        refs = {member['submission_id']: member['release'] for member in proof['members']}
        self.assertEqual(refs[second_id], common.rel(base / 'release.json'))


if __name__ == '__main__':
    unittest.main()
