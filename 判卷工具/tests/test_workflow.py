"""Synthetic workflow and interruption regressions; no real grading or visual attestations."""
from contextlib import ExitStack
from copy import deepcopy
import csv
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import pymupdf as pdf
import common
import configuration
import framework
import publication
import quality
import records
import runfiles
from test_records import fixture, review


PACKAGE = common.ROOT


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        (PACKAGE / 'tmp').mkdir(exist_ok=True)
        temp = tempfile.TemporaryDirectory(dir=PACKAGE / 'tmp')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        for name in ('判卷工具', '判卷指南'):
            shutil.copytree(PACKAGE / name, self.root / name,
                            ignore=shutil.ignore_patterns('__pycache__', '作业', '本机'))
        patches = ExitStack()
        self.addCleanup(patches.close)
        for module in (common, configuration, runfiles, publication):
            patches.enter_context(patch.object(module, 'ROOT', self.root))
        inputs = self.root / '作业'
        inputs.mkdir()
        for n in (1, 2):
            with pdf.open() as doc:
                for page_no in (1, 2):
                    p = doc.new_page()
                    p.insert_text((40, 40), f'SYNTHETIC WORKFLOW ONLY {n} / {page_no}')
                doc.save(inputs / f'synthetic-{n}.pdf')
        env = configuration.discover_environment()
        env['render_default_long_edge_px'] = 1000
        common.write_json(self.root / 'environment.json', env)
        self.start_run()

    def start_run(self, policy=None, name='workflow'):
        spec = {'assignment_id': 'synthetic-workflow', 'assignment_version': '1.0',
                'assignment_title': 'Synthetic workflow only',
                'course_profile': '判卷指南/课程/随机过程/scoring.json', 'input_dir': '作业',
                'problem_source': '判卷工具/tests/fixtures/problem.txt',
                'rubric': '判卷工具/tests/fixtures/rubric.md', 'rubric_version': '1.0',
                'materials': [], 'question_ids': ['2', '5'],
                'scoring': {'initial_score': '10', 'floor_score': '0', 'partial_missing_units': 1, 'missing_units': 3},
                'requirements': [{'requirement_id': q + '.result', 'question_id': q,
                    'required_output': 'Synthetic output', 'completion_criteria': 'Synthetic declaration only',
                    'allowed_equivalents': []} for q in ('2', '5')]}
        if policy is not None:
            spec['review_policy'] = policy
        scope = {'schema_version': '1.0', 'assignment_id': spec['assignment_id'], 'phase': 'production',
                 'authorization_note': 'Synthetic regression only; no real students or grades.',
                 'selection': {'kind': 'all_in_input_dir', 'files': []}, 'maximum_submissions': 2,
                 'allow_grading': True, 'allow_feedback_generation': True,
                 'calibration_gate': 'not_requested', 'teacher_gate_note': None}
        self.run = self.root / '批阅运行' / spec['assignment_id'] / name
        common.write_json(self.root / 'spec.json', spec)
        common.write_json(self.root / 'scope.json', scope)
        configuration.initialize(self.root / 'spec.json', self.root / 'scope.json', self.root / 'environment.json', self.run)
        _, self.ctx, entries = runfiles.load_run(self.run)
        self.folders = [common.resolve(e['output_dir']) for e in entries]
        for folder in self.folders:
            runfiles.prepare(folder / 'job.json')

    def accept_all(self):
        for folder in self.folders:
            job = common.read(folder / 'job.json')
            _, initial = fixture()
            initial.update(assignment_id=self.ctx.assignment['assignment_id'], run_id=self.run.name,
                           submission_id=folder.name, source=job['source'],
                           config_sha256=self.ctx.config_sha256, rubric_sha256=self.ctx.assignment['rubric']['sha256'])
            initial['questions'] = initial['questions'][:2]
            initial['reading']['regions'] = initial['reading']['regions'][:2]
            initial['reading']['images_viewed'] = [common.rel(folder / f'pages/page-{n:04}.png') for n in (1, 2)]
            for r in initial['reading']['regions']:
                r['image_path'] = initial['reading']['images_viewed'][r['page_no'] - 1]
            common.write_json(folder / 'initial.draft.json', initial)
            common.write_json(folder / 'audit.draft.json', self.audit(initial['agent_id'], ['2', '5']))
            runfiles.accept_initial(folder / 'job.json', folder / 'initial.draft.json', folder / 'audit.draft.json')

    def audit(self, author, qids):
        return {'author_id': author, 'requirement_checks': [
            {'requirement_id': q + '.result', 'logic': 'valid', 'completion': 'complete',
             'reason': 'Synthetic declaration, not a mathematical accuracy claim',
             'region_ids': ['region_' + q], 'issue_ids': []} for q in qids], 'issues': [], 'causal_links': []}

    def review_drafts(self, folder, rid='review-B', *, note_qids=None, review_qids=None, note_issues=None):
        note_qids = ['2', '5'] if note_qids is None else note_qids
        review_qids = ['2', '5'] if review_qids is None else review_qids
        initial = common.read(folder / 'initial.json')
        notes = {'author_id': rid, 'prior_exposure': False, 'source_sha256': initial['source']['sha256'],
                 'images_viewed': initial['reading']['images_viewed'], 'questions_reviewed': note_qids,
                 'requirement_checks': self.audit(rid, note_qids)['requirement_checks'], 'issues': note_issues or []}
        notes_path = folder / (rid + '.notes.draft.json')
        common.write_json(notes_path, notes)
        receipt = runfiles.seal_notes(folder / 'job.json', rid, notes_path)['receipt']
        data = review(initial, reviewer=rid, review_id=rid, qids=review_qids)
        data['initial_record_sha256'] = common.sha(folder / 'initial.json')
        data['images_viewed'] = initial['reading']['images_viewed']
        rp, ap = folder / (rid + '.draft.json'), folder / (rid + '.audit.draft.json')
        common.write_json(rp, data)
        common.write_json(ap, self.audit(rid, review_qids))
        return folder / 'job.json', rp, ap, receipt

    def review_all(self):
        for folder in self.folders:
            runfiles.accept_review(*self.review_drafts(folder))

    def test_bad_encoding_in_review_audit_does_not_create_acceptance_intent(self):
        self.accept_all()
        folder = self.folders[0]
        args = self.review_drafts(folder)
        audit_path = folder / 'review-B.audit.draft.json'
        audit = common.read(audit_path)
        audit['requirement_checks'][0]['reason'] = '合成说明已损坏�'
        common.write_json(audit_path, audit)
        with self.assertRaisesRegex(ValueError, r'review_audit\.requirement_checks\[0\]\.reason: encoding damage'):
            runfiles.accept_review(*args)
        self.assertFalse((folder / 'reviews/review-B.review.intent.json').exists())
        self.assertFalse((folder / 'reviews/review-B.review.json').exists())

    def closed_run(self):
        self.accept_all()
        runfiles.select_clean(self.run)
        self.review_all()
        report = runfiles.scan(self.run, write=True)
        self.assertEqual(report['counts'], {'ready': 2})

    def files(self):
        return {p.relative_to(self.root).as_posix(): common.sha(p) for p in self.root.rglob('*') if p.is_file()}

    def test_initial_to_independent_review_final_and_export(self):
        self.closed_run()
        for folder in self.folders:
            record, _ = publication.validate_current_final(folder / 'final.json')
            self.assertEqual(record['release']['score'], '10.0')
            job = common.read(folder / 'job.json')
            self.assertTrue(common.resolve(job['role_spec_path']).is_file())
        self.assertEqual(framework.export(self.run)['pending'], 0)
        with (self.run / 'summary.csv').open(encoding='utf-8-sig') as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual([r['confirmed_score'] for r in rows], ['10.0', '10.0'])

    def test_no_confirmed_score_or_output_before_sample(self):
        self.accept_all()
        report = runfiles.scan(self.run, write=True)
        self.assertEqual(report['counts'], {'awaits_sampling': 2})
        self.assertFalse(any((f / 'final.json').exists() for f in self.folders))
        self.assertEqual(framework.export(self.run)['pending'], 2)
        with (self.run / 'summary.csv').open(encoding='utf-8-sig') as handle:
            self.assertTrue(all(not r['confirmed_score'] for r in csv.DictReader(handle)))
        with self.assertRaisesRegex(ValueError, 'valid clean sample required'):
            publication.validate_current_final(self.folders[0] / 'final.json')
        with self.assertRaisesRegex(ValueError, 'valid clean sample required'):
            publication.release(self.run)
        runfiles.select_clean(self.run)
        self.assertEqual(runfiles.scan(self.run)['counts'], {'needs_review': 2})

    def test_explicit_zero_sample_is_distinct_from_no_selection(self):
        self.start_run({'no_deduction_sample_min': 0, 'no_deduction_sample_fraction': '0'}, 'zero-sample')
        self.accept_all()
        self.assertEqual(runfiles.scan(self.run)['counts'], {'awaits_sampling': 2})
        selection = runfiles.select_clean(self.run)
        self.assertEqual(selection['selected_ids'], [])
        self.assertEqual(runfiles.scan(self.run, write=True)['counts'], {'ready': 2})

    def test_corrupt_local_job_or_source_does_not_abort_other_students(self):
        self.accept_all()
        for leaf in ('job.json', 'source.json'):
            with self.subTest(leaf=leaf):
                path = self.folders[0] / leaf
                original = path.read_bytes()
                path.write_bytes(original + b'\n')
                before = self.files()
                report = runfiles.scan(self.run)
                self.assertEqual(report['counts'], {'awaits_sampling': 1, 'missing_invalid_or_stale': 1})
                self.assertEqual(before, self.files())
                path.write_bytes(original)

    def test_changed_initial_invalidates_sample_but_returns_every_status(self):
        self.closed_run()
        path = self.folders[0] / 'initial.json'
        original = path.read_bytes()
        path.write_bytes(original + b'\n')
        before = self.files()
        report = runfiles.scan(self.run)
        self.assertEqual(report['clean_sampling'], 'invalid')
        self.assertEqual(report['counts'], {'missing_invalid_or_stale': 1, 'sampling_invalid': 1})
        self.assertEqual(before, self.files())
        self.assertEqual(framework.export(self.run)['pending'], 2)
        with self.assertRaisesRegex(ValueError, 'valid clean sample required'):
            publication.release(self.run)
        path.write_bytes(original)
        self.assertEqual(runfiles.scan(self.run)['counts'], {'ready': 2})

    def test_changed_shared_policy_still_blocks_entire_run(self):
        path = self.run / 'snapshot/assignment.json'
        path.write_bytes(path.read_bytes() + b'\n')
        with self.assertRaisesRegex(ValueError, 'dependency changed'):
            runfiles.scan(self.run)

    def test_sample_cannot_omit_required_reviews(self):
        self.closed_run()
        path = self.run / 'clean_review_selection.json'
        sample = common.read(path)
        sample['selected_ids'] = []
        common.write_json(path, sample)
        self.assertEqual(runfiles.scan(self.run)['counts'], {'sampling_invalid': 2})
        with self.assertRaisesRegex(ValueError, 'valid clean sample required'):
            publication.validate_current_final(self.folders[0] / 'final.json')

    def test_check_is_read_only_for_closed_run(self):
        self.closed_run()
        before = self.files()
        self.assertEqual(runfiles.scan(self.run)['counts'], {'ready': 2})
        self.assertEqual(before, self.files())

    def test_review_retries_across_every_stage_write_boundary(self):
        self.accept_all()
        folder = self.folders[0]
        for stage in ('intent', 'subject', 'audit', 'commit'):
            with self.subTest(stage=stage):
                rid = 'review-' + stage
                args = self.review_drafts(folder, rid)
                target = folder / 'reviews' / (rid + '.review.json')
                fail_path = {'intent': runfiles.intent_path(target), 'subject': target,
                             'audit': runfiles.audit_path(target), 'commit': runfiles.commit_path(target)}[stage]
                attr = 'write_bytes' if stage == 'subject' else 'write_json'
                real = getattr(runfiles, attr)
                def interrupt(path, *a, **kw):
                    if Path(path) == fail_path:
                        raise OSError('injected stage interruption')
                    return real(path, *a, **kw)
                with patch.object(runfiles, attr, interrupt), self.assertRaisesRegex(OSError, 'injected'):
                    runfiles.accept_review(*args)
                runfiles.accept_review(*args)
                runfiles.verify_commit(target)
                before = self.files()
                runfiles.accept_review(*args)
                self.assertEqual(before, self.files())

    def test_interrupted_review_cannot_change_subject_or_audit_on_retry(self):
        self.accept_all()
        folder = self.folders[0]
        args = self.review_drafts(folder)
        target = folder / 'reviews/review-B.review.json'
        real = runfiles.write_json
        def interrupt(path, *a, **kw):
            if Path(path) == runfiles.audit_path(target):
                raise OSError('injected')
            return real(path, *a, **kw)
        with patch.object(runfiles, 'write_json', interrupt), self.assertRaises(OSError):
            runfiles.accept_review(*args)
        original = args[1].read_bytes()
        args[1].write_bytes(original + b'\n')
        with self.assertRaisesRegex(ValueError, 'exact original subject'):
            runfiles.accept_review(*args)
        args[1].write_bytes(original)
        audit = common.read(args[2])
        changed = deepcopy(audit)
        changed['requirement_checks'][0]['reason'] = 'Changed after interruption'
        common.write_json(args[2], changed)
        with self.assertRaisesRegex(ValueError, 'immutable file'):
            runfiles.accept_review(*args)
        common.write_json(args[2], audit)
        runfiles.accept_review(*args)

    def test_partial_blind_notes_cannot_support_full_review(self):
        self.accept_all()
        args = self.review_drafts(self.folders[0], note_qids=['2'])
        with self.assertRaisesRegex(records.ValidationError, 'review question scope'):
            runfiles.accept_review(*args)
        self.assertFalse((self.folders[0] / 'reviews/review-B.review.json').exists())

    def test_full_blind_notes_can_support_a_partial_review_without_losing_outside_notes(self):
        self.accept_all()
        folder = self.folders[0]
        args = self.review_drafts(folder, review_qids=['2'], note_issues=[
            {'issue_id': 'outside', 'requirement_id': '5.result', 'observation': 'Outside this partial review'}])
        runfiles.accept_review(*args)
        receipt = common.read(common.resolve(args[3]))
        self.assertEqual(common.read(common.resolve(receipt['notes_path']))['issues'][0]['issue_id'], 'outside')
        self.assertEqual(common.read(folder / 'reviews/review-B.review.json')['questions_reviewed'], ['2'])

    def test_legacy_completed_review_retry_cannot_poison_recovery_intent(self):
        self.accept_all()
        folder = self.folders[0]
        args = self.review_drafts(folder)
        runfiles.accept_review(*args)
        target = folder / 'reviews/review-B.review.json'
        intent = runfiles.intent_path(target)
        intent.unlink()  # Simulate a completed stage written by the older protocol.
        original = args[1].read_bytes()
        args[1].write_bytes(original + b'\n')
        with self.assertRaisesRegex(ValueError, 'exact original subject'):
            runfiles.accept_review(*args)
        self.assertFalse(intent.exists())
        args[1].write_bytes(original)
        audit = common.read(args[2])
        changed = deepcopy(audit)
        changed['requirement_checks'][0]['reason'] = 'Changed legacy audit'
        common.write_json(args[2], changed)
        with self.assertRaisesRegex(ValueError, 'original audit'):
            runfiles.accept_review(*args)
        self.assertFalse(intent.exists())
        common.write_json(args[2], audit)
        runfiles.accept_review(*args)
        runfiles.verify_commit(target)

    def test_missing_blind_completion_requirement_is_rejected(self):
        self.accept_all()
        folder = self.folders[0]
        args = self.review_drafts(folder)
        receipt = common.read(common.resolve(args[3]))
        path = common.resolve(receipt['notes_path'])
        notes = common.read(path)
        notes['requirement_checks'] = notes['requirement_checks'][:1]
        common.write_json(path, notes)
        # Rebind deliberately to isolate scope checking from byte-integrity checking.
        receipt['bindings'][common.rel(path)] = common.sha(path)
        common.write_json(common.resolve(args[3]), receipt)
        with self.assertRaisesRegex(records.ValidationError, 'review completion requirements'):
            runfiles.accept_review(*args)

    def test_blind_issue_cannot_be_assigned_to_another_requirement(self):
        self.accept_all()
        args = self.review_drafts(self.folders[0], note_issues=[{'issue_id': 'n1', 'requirement_id': '2.result',
                                                              'observation': 'Synthetic tentative observation'}])
        audit = common.read(args[2])
        audit['issues'] = [{'issue_id': 'i1', 'requirement_id': '5.result', 'note_issue_id': 'n1',
                            'disposition': 'rejected', 'reason': 'Synthetic rejection'}]
        audit['requirement_checks'][1]['issue_ids'] = ['i1']
        common.write_json(args[2], audit)
        with self.assertRaisesRegex(records.ValidationError, 'another requirement'):
            runfiles.accept_review(*args)

    def publication_inputs(self):
        self.closed_run()
        for folder in self.folders:
            # Only the PDF/visual inspection prerequisite is simulated in transaction tests.
            source = common.resolve(common.read(folder / 'job.json')['source']['path'])
            (folder / 'feedback.pdf').write_bytes(source.read_bytes())
            common.write_json(folder / 'qa.json', {'status': 'passed', 'all_pages_actually_viewed': True,
                                                  'issues': [], 'bindings': {}})

    def test_publication_retries_at_transaction_boundaries(self):
        self.publication_inputs()
        with patch.object(publication, 'inspect_output', return_value={'issues': [], 'bindings': {}}):
            for stage in ('transaction', 'manifest', 'directory', 'pointer'):
                with self.subTest(stage=stage):
                    real_json, real_replace = publication.write_json, publication.os.replace
                    def interrupt_json(path, *a, **kw):
                        leaf = Path(path).name
                        if (stage == 'transaction' and leaf == 'transaction.json') or (stage == 'pointer' and leaf == 'current.json'):
                            raise OSError('injected publication interruption')
                        answer = real_json(path, *a, **kw)
                        if stage == 'manifest' and leaf == 'release.json':
                            raise OSError('injected publication interruption')
                        return answer
                    def interrupt_replace(src, dst):
                        if stage == 'directory' and Path(src).is_dir() and Path(src).name.startswith('.staging-'):
                            raise OSError('injected publication interruption')
                        return real_replace(src, dst)
                    with patch.object(publication, 'write_json', interrupt_json), \
                         patch.object(publication.os, 'replace', interrupt_replace), self.assertRaisesRegex(OSError, 'injected'):
                        publication.release(self.run, write=True, transaction=stage)
                    answer = publication.release(self.run, write=True, transaction=stage)
                    directory = common.resolve(answer['directory'])
                    manifest = common.read(directory / 'release.json')
                    self.assertNotIn(common.rel(directory / 'release.json'), manifest['files'])
                    common.verify_binding(manifest['files'])
                    self.assertEqual(common.read(directory.parent / 'current.json')['transaction'], stage)
                    before = self.files()
                    publication.release(self.run, write=True, transaction=stage)
                    self.assertEqual(before, self.files())

    def test_publication_retry_rejects_changed_inputs(self):
        self.publication_inputs()
        with patch.object(publication, 'inspect_output', return_value={'issues': [], 'bindings': {}}):
            real = publication.os.replace
            def interrupt(src, dst):
                if Path(src).is_dir() and Path(src).name.startswith('.staging-'):
                    raise OSError('injected')
                return real(src, dst)
            with patch.object(publication.os, 'replace', interrupt), self.assertRaises(OSError):
                publication.release(self.run, write=True, transaction='changed-input')
            source = self.folders[0] / 'feedback.pdf'
            source.write_bytes(source.read_bytes() + b'\n')
            with self.assertRaisesRegex(ValueError, 'immutable file'):
                publication.release(self.run, write=True, transaction='changed-input')


if __name__ == '__main__':
    unittest.main(verbosity=2)
