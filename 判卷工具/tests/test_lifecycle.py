"""Anonymous regressions for append-only decisions and adjustment arithmetic."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import common
import lifecycle
import records
from test_records import fixture, finding, review, adjudication


class LifecycleTest(unittest.TestCase):
    def setUp(self):
        (common.ROOT / 'tmp').mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=common.ROOT / 'tmp')
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.question, self.reply = self.folder / 'question.txt', self.folder / 'reply.txt'
        self.question.write_text('Synthetic question only', encoding='utf-8')
        self.reply.write_text('Synthetic explicit teacher decision only', encoding='utf-8')
        self.config, self.initial = fixture()
        self.ctx = records.load_config(self.config)

    def entry(self, identifier, kind, payload, *, authority='teacher', actor='teacher', supersedes=None, adjustment=False):
        key = 'adjustment_id' if adjustment else 'event_id'
        evidence = common.binding([self.question, self.reply])
        return {**lifecycle.expected_binding(self.initial, self.ctx), 'schema_version': '1.0',
                key: identifier, 'kind': kind, 'payload': payload, 'actor_id': actor,
                'authority': authority, 'reason': 'Synthetic explicit decision', 'supersedes': supersedes,
                'evidence_bindings': evidence, 'teacher_reply':
                    {'question_path': common.rel(self.question), 'question_sha256': common.sha(self.question),
                     'reply_path': common.rel(self.reply), 'reply_sha256': common.sha(self.reply)} if authority == 'teacher' else None}

    def adjustment(self, identifier='adjust-1', kind='finding', target='a', units=0, supersedes=None):
        return self.entry(identifier, 'deduction_adjustment',
            {'scope': {'kind': kind, 'question_id': '2', 'target_id': target}, 'units': units},
            supersedes=supersedes, adjustment=True)

    def final(self, *, events=(), adjustments=(), reviews=None):
        return records.finalize_record(self.initial, reviews or [review(self.initial)], None, self.ctx,
                                       events=events, adjustments=adjustments)

    def test_waiver_recomputes_cap_instead_of_adding_back_points(self):
        self.initial['questions'][0]['findings'] = [finding(c, c) for c in 'abcd']
        before = deepcopy(self.initial)
        baseline = self.final()
        waiver = self.adjustment()
        adjusted = self.final(adjustments=[waiver])
        self.assertEqual(baseline['release']['score'], '8.5')
        self.assertEqual(adjusted['release']['score'], '8.5')
        self.assertEqual(adjusted['questions'][0]['findings'][0]['proposed_units'], 1)
        self.assertEqual(adjusted['questions'][0]['findings'][0]['applied_units'], 0)
        self.assertTrue(all(f['review_state'] == 'confirmed' for f in adjusted['questions'][0]['findings']))
        self.assertEqual(before, self.initial)
        records.validate_record(adjusted, self.config, initial=self.initial, reviews=[review(self.initial)], adjustments=[waiver])

    def test_finding_waiver_does_not_implicitly_waive_entire_root(self):
        self.initial['questions'][0]['findings'] = [finding('a', 'shared'), finding('b', 'shared')]
        only_a = self.final(adjustments=[self.adjustment()])
        self.assertEqual(only_a['questions'][0]['final_units'], 1)
        root = self.final(adjustments=[self.adjustment(kind='root', target='shared')])
        self.assertEqual(root['release']['score'], '10.0')
        self.assertEqual([f['applied_units'] for f in root['questions'][0]['findings']], [0, 0])

    def test_explicit_root_charge_is_once_under_per_occurrence_policy(self):
        self.config['scoring']['cascade_policy'] = 'each_independent_finding'
        self.ctx = records.load_config(self.config)
        self.initial['config_sha256'] = self.ctx.config_sha256
        self.initial['questions'][0]['findings'] = [finding('a', 'shared'), finding('b', 'shared'), finding('c', 'other')]
        result = self.final(adjustments=[self.adjustment(kind='root', target='shared', units=1)])
        self.assertEqual(result['questions'][0]['final_units'], 2)
        self.assertEqual([f['applied_units'] for f in result['questions'][0]['findings']], [1, 0, 1])

    def test_explicit_replacement_and_branch_rejection(self):
        self.initial['questions'][0]['findings'] = [finding('a', 'a')]
        waiver = self.adjustment()
        restore = self.adjustment('adjust-2', units=2, supersedes='adjust-1')
        restored = self.final(adjustments=[waiver, restore])
        self.assertEqual(restored['questions'][0]['findings'][0]['proposed_units'], 1)
        self.assertEqual(restored['questions'][0]['findings'][0]['applied_units'], 2)
        branch = self.adjustment('adjust-3', units=1, supersedes='adjust-1')
        with self.assertRaisesRegex(records.ValidationError, 'branches'):
            self.final(adjustments=[waiver, restore, branch])

    def test_question_waiver_retains_confirmed_facts(self):
        self.initial['questions'][0]['findings'] = [finding('a', 'a'), finding('b', 'b')]
        result = self.final(adjustments=[self.adjustment(kind='question', target='2')])
        self.assertEqual(result['release']['score'], '10.0')
        self.assertEqual([f['proposed_units'] for f in result['questions'][0]['findings']], [1, 1])
        self.assertTrue(all(f['review_state'] == 'confirmed' for f in result['questions'][0]['findings']))

    def test_adjusted_units_still_obey_question_cap_and_total_floor(self):
        self.config['scoring']['initial_score'] = '0.5'
        self.ctx = records.load_config(self.config)
        self.initial['config_sha256'] = self.ctx.config_sha256
        self.initial['questions'][0]['findings'] = [finding('a', 'a')]
        adjusted = self.final(adjustments=[self.adjustment(units=8)])
        self.assertEqual(adjusted['questions'][0]['final_units'], 3)
        self.assertEqual(adjusted['questions'][0]['findings'][0]['applied_units'], 3)
        self.assertEqual(adjusted['release']['score'], '0')

    def test_adjustment_does_not_confirm_unreviewed_fact(self):
        self.initial['questions'][0]['findings'] = [finding('a', 'a')]
        unclosed = review(self.initial)
        unclosed['finding_decisions'] = []
        self.assertIsNone(self.final(adjustments=[self.adjustment()], reviews=[unclosed])['release']['score'])

    def test_adjustment_requires_real_teacher_text_and_exact_binding(self):
        self.initial['questions'][0]['findings'] = [finding('a', 'a')]
        invalid = self.adjustment()
        invalid['teacher_reply'] = None
        with self.assertRaisesRegex(records.ValidationError, 'original reply'):
            self.final(adjustments=[invalid])
        invalid = self.adjustment()
        invalid['source_sha256'] = '0' * 64
        with self.assertRaisesRegex(records.ValidationError, 'binding mismatch'):
            self.final(adjustments=[invalid])
        invalid = self.adjustment()
        invalid['authority'] = 'controller'; invalid['teacher_reply'] = None
        with self.assertRaisesRegex(records.ValidationError, 'actual teacher'):
            self.final(adjustments=[invalid])

    def test_identity_confirmation_does_not_mutate_initial_or_math(self):
        self.initial['identity'].update(status='unverified', student_id=None, name=None)
        original = deepcopy(self.initial)
        event = self.entry('identity-1', 'identity_confirmed',
            {'identity': {'status': 'confirmed', 'student_id': 'SYNTHETIC_NEW', 'name': 'Anonymous'}})
        result = self.final(events=[event])
        self.assertEqual(result['release']['score'], '10.0')
        self.assertEqual(result['identity']['name'], 'Anonymous')
        self.assertEqual(self.initial, original)
        records.validate_record(result, self.config, initial=self.initial, reviews=[review(self.initial)], events=[event])

    def test_invalidation_excludes_vote_and_preserves_other_disagreement(self):
        self.initial['questions'][0]['findings'] = [finding('a', 'a')]
        first, second, third = review(self.initial), review(self.initial, reviewer='C', review_id='review-C'), review(self.initial, reviewer='D', review_id='review-D')
        second['finding_decisions'][0]['decision'] = 'rejected'
        third['question_checks'][0]['decision'] = 'needs_human'
        self.assertIsNone(self.final(reviews=[first, second])['release']['score'])
        event = self.entry('invalidate-1', 'review_invalidated',
            {'review_id': second['review_id'], 'review_sha256': records.canonical_sha256(second)})
        result = self.final(reviews=[first, second], events=[event])
        self.assertEqual(result['release']['score'], '9.5')
        self.assertIsNone(self.final(reviews=[first, second, third], events=[event])['release']['score'])

    def test_targeted_workflow_wait_closes_without_overriding_real_dispute(self):
        first = review(self.initial)
        added = finding('new', 'new', units=0, kind='minor_note')
        first['additional_findings'] = [{'question_id': '2', **added}]
        first['question_checks'][0]['decision'] = 'needs_human'
        second = review(self.initial, reviewer='C', review_id='review-C')
        second['finding_decisions'] = [{'finding_id': 'new', 'decision': 'confirmed',
            'reason': 'Synthetic confirmation', 'evidence_region_ids': ['region_2']}]
        self.assertIsNone(self.final(reviews=[first, second])['release']['score'])
        event = self.entry('wait-1', 'waiting_resolved', {
            'review_id': first['review_id'], 'review_sha256': records.canonical_sha256(first),
            'question_id': '2', 'waiting_only': True, 'finding_ids': ['new'],
            'confirming_review_ids': ['review-C']}, authority='independent_reviewer', actor=first['reviewer_agent_id'])
        self.assertEqual(self.final(reviews=[first, second], events=[event])['release']['score'], '10.0')
        third = review(self.initial, reviewer='D', review_id='review-D')
        third['question_checks'][0]['decision'] = 'needs_human'
        self.assertIsNone(self.final(reviews=[first, second, third], events=[event])['release']['score'])

    def test_independent_resolution_cannot_close_policy_uncertainty(self):
        self.initial['questions'][0]['uncertainties'] = [{'uncertainty_id': 'u', 'kind': 'policy',
            'description': 'Synthetic policy ambiguity', 'region_ids': ['region_2'],
            'score_relevant': True, 'resolved': False, 'resolution': None}]
        event = self.entry('resolve-1', 'uncertainty_resolved', {'question_id': '2', 'uncertainty_id': 'u'},
                           authority='independent_reviewer', actor='reviewer_B')
        with self.assertRaisesRegex(records.ValidationError, 'policy uncertainty'):
            self.final(events=[event])
        teacher = self.entry('resolve-2', 'uncertainty_resolved', {'question_id': '2', 'uncertainty_id': 'u'})
        self.assertEqual(self.final(events=[teacher])['release']['score'], '10.0')

    def test_invalidated_reviewer_cannot_supply_resolution_authority(self):
        first, second = review(self.initial), review(self.initial, reviewer='C', review_id='review-C')
        invalidation = self.entry('invalidate-1', 'review_invalidated',
            {'review_id': first['review_id'], 'review_sha256': records.canonical_sha256(first)})
        self.initial['questions'][0]['uncertainties'] = [{'uncertainty_id': 'u', 'kind': 'mathematical',
            'description': 'Synthetic factual ambiguity', 'region_ids': ['region_2'],
            'score_relevant': True, 'resolved': False, 'resolution': None}]
        # Rebind after the initial changed, just as actual file hashes require.
        first, second = review(self.initial), review(self.initial, reviewer='C', review_id='review-C')
        invalidation = self.entry('invalidate-1', 'review_invalidated',
            {'review_id': first['review_id'], 'review_sha256': records.canonical_sha256(first)})
        resolution = self.entry('resolve-1', 'uncertainty_resolved', {'question_id': '2', 'uncertainty_id': 'u'},
                                authority='independent_reviewer', actor='reviewer_B')
        with self.assertRaisesRegex(records.ValidationError, 'invalidated review cannot resolve'):
            self.final(reviews=[first, second], events=[resolution, invalidation])
        self.initial['questions'][0]['reading_state'] = 'uncertain'
        first, second = review(self.initial), review(self.initial, reviewer='C', review_id='review-C')
        invalidation = self.entry('invalidate-1', 'review_invalidated',
            {'review_id': first['review_id'], 'review_sha256': records.canonical_sha256(first)})
        resolution = self.entry('reading-1', 'reading_resolved', {'question_id': '2'},
                                authority='independent_reviewer', actor='reviewer_B')
        with self.assertRaisesRegex(records.ValidationError, 'invalidated review cannot resolve'):
            self.final(reviews=[first, second], events=[resolution, invalidation])

    def test_teacher_pending_ruling_requires_explicit_teacher_replacement(self):
        self.initial['questions'][0]['uncertainties'] = [{'uncertainty_id': 'u', 'kind': 'mathematical',
            'description': 'Synthetic factual ambiguity', 'region_ids': ['region_2'],
            'score_relevant': True, 'resolved': False, 'resolution': None}]
        ruling = adjudication(self.initial, [{'target': 'uncertainty', 'target_id': 'u',
            'decision': 'needs_human', 'actor_id': 'teacher', 'authority': 'teacher', 'reason': 'Synthetic explicit pending decision'}])
        independent = self.entry('resolve-1', 'uncertainty_resolved', {'question_id': '2', 'uncertainty_id': 'u'},
                                 authority='independent_reviewer', actor='reviewer_B')
        with self.assertRaisesRegex(records.ValidationError, 'explicit teacher replacement'):
            records.finalize_record(self.initial, [review(self.initial)], ruling, self.ctx, events=[independent])
        teacher = self.entry('resolve-2', 'uncertainty_resolved', {'question_id': '2', 'uncertainty_id': 'u'})
        with self.assertRaisesRegex(records.ValidationError, 'explicit teacher replacement'):
            records.finalize_record(self.initial, [review(self.initial)], ruling, self.ctx, events=[teacher])
        teacher['payload']['supersedes_ruling'] = 'rulings#decisions/0'
        self.assertEqual(records.finalize_record(self.initial, [review(self.initial)], ruling, self.ctx,
                                               events=[teacher])['release']['score'], '10.0')
        self.initial['questions'][0]['uncertainties'] = []
        self.initial['questions'][0]['reading_state'] = 'uncertain'
        ruling = adjudication(self.initial, [{'target': 'reading', 'target_id': '2',
            'decision': 'needs_human', 'actor_id': 'teacher', 'authority': 'teacher', 'reason': 'Synthetic reading pending'}])
        independent = self.entry('reading-1', 'reading_resolved', {'question_id': '2'},
                                 authority='independent_reviewer', actor='reviewer_B')
        with self.assertRaisesRegex(records.ValidationError, 'explicit teacher replacement'):
            records.finalize_record(self.initial, [review(self.initial)], ruling, self.ctx, events=[independent])

    def test_rejected_historical_vertex_does_not_require_false_causal_link(self):
        import quality
        from tests.test_quality import QualityTest
        h = QualityTest(methodName='runTest'); h.setUp(); self.addCleanup(h.tearDown)
        h.issue('a-issue', 'a'); h.issue('b-issue', 'b')
        for f in h.initial['questions'][0]['findings']:
            f['root_cause_id'] = 'shared'
        h.draft['causal_links'] = [{'upstream': 'a', 'downstream': 'b', 'used_expression': 'Synthetic use',
            'reason': 'Synthetic dependency', 'correction_check': 'Synthetic correction', 'region_ids': ['region_2']}]
        h.validate()
        rev = review(h.initial)
        rev['initial_record_sha256'] = common.sha(h.ip)
        rev['images_viewed'] = h.initial['reading']['images_viewed']
        rev['finding_decisions'][1]['decision'] = 'rejected'
        rp = h.folder / 'review.json'; common.write_json(rp, rev)
        notes = {'author_id': rev['reviewer_agent_id'], 'prior_exposure': False,
            'source_sha256': h.initial['source']['sha256'], 'images_viewed': h.initial['reading']['images_viewed'],
            'requirement_checks': h.draft['requirement_checks'],
            'issues': [{'issue_id': 'n-a', 'requirement_id': '2.result', 'observation': 'Synthetic a'},
                       {'issue_id': 'n-b', 'requirement_id': '2.result', 'observation': 'Synthetic b rejected'}]}
        np = h.folder / 'notes.json'; common.write_json(np, notes)
        receipt = h.folder / 'receipt.json'; common.write_json(receipt, {'author_id': rev['reviewer_agent_id'],
            'notes_path': common.rel(np), 'bindings': common.binding([np, h.spec_path] + [common.resolve(p) for p in notes['images_viewed']])})
        audit = deepcopy(h.draft); audit['author_id'] = rev['reviewer_agent_id']; audit['causal_links'] = []
        audit['issues'][0]['note_issue_id'] = 'n-a'
        audit['issues'][1].update(disposition='rejected', note_issue_id='n-b')
        bound = quality.bind_audit(audit, rp, h.ip, h.spec_path, kind='review', receipt=receipt)
        quality.validate_audit(bound, rp, h.ip, h.spec_path, h.config, all_reviews=[rev], receipt_path=receipt)
        rev['finding_decisions'][1]['decision'] = 'confirmed'; common.write_json(rp, rev)
        audit['issues'][1]['disposition'] = 'error'
        bound = quality.bind_audit(audit, rp, h.ip, h.spec_path, kind='review', receipt=receipt)
        with self.assertRaisesRegex(records.ValidationError, 'explicit dependency chain'):
            quality.validate_audit(bound, rp, h.ip, h.spec_path, h.config, all_reviews=[rev], receipt_path=receipt)


class LifecycleWorkflowTest(unittest.TestCase):
    def setUp(self):
        from tests.test_workflow import WorkflowTest
        self.h = WorkflowTest(methodName='runTest')
        self.h.setUp()
        self.addCleanup(self.h.doCleanups)
        self.folder = self.h.folders[0]

    def teacher_files(self):
        question, reply = self.h.root / 'question.txt', self.h.root / 'reply.txt'
        question.write_text('Synthetic identity question', encoding='utf-8')
        reply.write_text('Synthetic teacher confirmation', encoding='utf-8')
        return question, reply

    def identity_draft(self, identifier='identity-1', supersedes=None):
        draft = self.folder / (identifier + '.draft.json')
        common.write_json(draft, {'event_id': identifier, 'kind': 'identity_confirmed',
            'actor_id': 'teacher', 'authority': 'teacher', 'reason': 'Synthetic identity correction',
            'supersedes': supersedes,
            'payload': {'identity': {'student_id': 'SYNTHETIC_REPAIRED', 'name': 'Anonymous', 'status': 'confirmed'}}})
        return draft

    def test_event_commit_retry_and_current_final_dependencies(self):
        import runfiles
        self.h.closed_run()
        before = (self.folder / 'initial.json').read_bytes()
        draft = self.folder / 'identity.draft.json'
        value = {'event_id': 'identity-1', 'kind': 'identity_confirmed', 'actor_id': 'teacher',
                 'authority': 'teacher', 'reason': 'Synthetic identity correction only',
                 'payload': {'identity': {'student_id': 'SYNTHETIC_REPAIRED', 'name': 'Anonymous', 'status': 'confirmed'}}}
        common.write_json(draft, value)
        question, reply = self.teacher_files()
        accepted = lifecycle.record_event(self.folder / 'job.json', draft, question, reply)
        self.assertEqual(lifecycle.record_event(self.folder / 'job.json', draft, question, reply), accepted)
        common.write_json(draft, dict(reversed(value.items())))
        self.assertEqual(lifecycle.record_event(self.folder / 'job.json', draft, question, reply), accepted)
        self.assertEqual(runfiles.scan(self.h.run)['submissions'][0]['state'], 'stale_final')
        runfiles.scan(self.h.run, write=True)
        final = common.read(self.folder / 'final.json')
        self.assertEqual(final['identity']['student_id'], 'SYNTHETIC_REPAIRED')
        self.assertEqual(final['release']['score'], '10.0')
        self.assertEqual((self.folder / 'initial.json').read_bytes(), before)
        self.assertIn(accepted['path'], common.read(self.folder / 'final_dependencies.json')['bindings'])
        value['reason'] = 'different retry'
        common.write_json(draft, value)
        with self.assertRaisesRegex(records.ValidationError, 'same content'):
            lifecycle.record_event(self.folder / 'job.json', draft, question, reply)

    def test_event_captures_supplemental_evidence_and_teacher_text(self):
        import runfiles
        self.h.closed_run()
        draft = self.identity_draft()
        question, reply = self.teacher_files()
        appendix = self.h.root / 'appendix.txt'
        appendix.write_text('Synthetic supporting evidence', encoding='utf-8')
        originals = (question, reply, appendix)
        original_bytes = {common.rel(path): path.read_bytes() for path in originals}
        value = common.read(draft)
        value['evidence_bindings'] = common.binding([appendix, question])
        common.write_json(draft, value)

        accepted = lifecycle.record_event(self.folder / 'job.json', draft, question, reply)
        path = common.resolve(accepted['path'])
        stored = common.read(path)
        self.assertEqual(set(stored['evidence_sources']), set(original_bytes))
        for source, captured in stored['evidence_sources'].items():
            snapshot = common.resolve(captured)
            self.assertEqual(snapshot.parent, self.h.run / 'evidence' / 'sha256')
            self.assertEqual(snapshot.read_bytes(), original_bytes[source])
            self.assertEqual(common.sha(snapshot), stored['evidence_bindings'][captured])
        self.assertEqual(stored['teacher_reply']['question_path'], stored['evidence_sources'][common.rel(question)])
        self.assertEqual(stored['teacher_reply']['reply_path'], stored['evidence_sources'][common.rel(reply)])

        runfiles.scan(self.h.run, write=True)
        before_edit = runfiles.scan(self.h.run)['submissions'][0]
        self.assertIn(before_edit['state'], {'ready', 'final'})
        for original in originals:
            original.write_text('Different contents after record acceptance', encoding='utf-8')
        self.assertEqual(runfiles.scan(self.h.run)['submissions'][0], before_edit)
        dependencies = common.read(self.folder / 'final_dependencies.json')['bindings']
        self.assertTrue(set(stored['evidence_bindings']) <= set(dependencies))
        self.assertTrue(set(original_bytes).isdisjoint(dependencies))
        common.resolve(stored['teacher_reply']['reply_path']).write_text('Tampered snapshot', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'dependency changed'):
            lifecycle.load_events(self.folder, self.folder / 'initial.json', self.h.ctx)

    def test_claimed_hash_of_teacher_evidence_cannot_be_overwritten(self):
        self.h.closed_run()
        draft = self.identity_draft()
        question, reply = self.teacher_files()
        value = common.read(draft)
        value['evidence_bindings'] = common.binding([reply])
        common.write_json(draft, value)
        reply.write_text('Teacher text changed after hash was bound', encoding='utf-8')

        with self.assertRaisesRegex(ValueError, 'evidence SHA-256 mismatch'):
            lifecycle.record_event(self.folder / 'job.json', draft, question, reply)
        self.assertEqual(lifecycle.event_paths(self.folder), [])

    def test_existing_legacy_event_replays_and_keeps_exact_retry_bytes(self):
        self.h.closed_run()
        draft = self.identity_draft()
        question, reply = self.teacher_files()
        job = self.folder / 'job.json'
        with patch.object(lifecycle, '_bind_evidence',
                          side_effect=lambda value, draft, run, question, reply:
                          lifecycle._bind_legacy_evidence(value, draft, question, reply)):
            old = lifecycle.record_event(job, draft, question, reply)
        path = common.resolve(old['path'])
        original = path.read_bytes()
        self.assertNotIn('evidence_sources', common.read(path))
        self.assertEqual(lifecycle.load_events(self.folder, self.folder / 'initial.json', self.h.ctx), [path])
        self.assertEqual(lifecycle.record_event(job, draft, question, reply), old)
        self.assertEqual(path.read_bytes(), original)

    def test_invalidation_keeps_historical_review_file(self):
        import runfiles
        self.h.closed_run()
        job, rp, ap, receipt = self.h.review_drafts(self.folder, rid='review-C')
        data = common.read(rp); data['question_checks'][0]['decision'] = 'needs_human'
        common.write_json(rp, data)
        accepted = runfiles.accept_review(job, rp, ap, receipt)
        review_path = common.resolve(accepted['path'])
        self.assertEqual(runfiles.scan(self.h.run)['submissions'][0]['state'], 'stale_final')
        draft = self.folder / 'invalidate.draft.json'
        common.write_json(draft, {'event_id': 'invalidate-C', 'kind': 'review_invalidated', 'actor_id': 'teacher',
            'authority': 'teacher', 'reason': 'Synthetic invalid review withdrawal',
            'payload': {'review_id': 'review-C', 'review_sha256': common.sha(review_path)}})
        question, reply = self.teacher_files()
        lifecycle.record_event(job, draft, question, reply)
        self.assertTrue(review_path.exists())
        self.assertNotIn(review_path, runfiles.review_paths(self.folder))
        runfiles.scan(self.h.run, write=True)
        self.assertEqual(common.read(self.folder / 'final.json')['release']['score'], '10.0')
        self.assertIn(common.rel(review_path), common.read(self.folder / 'final_dependencies.json')['bindings'])

    def test_catalog_and_orphan_commit_prevent_silent_event_loss(self):
        self.h.closed_run()
        draft = self.identity_draft()
        question, reply = self.teacher_files()
        accepted = lifecycle.record_event(self.folder / 'job.json', draft, question, reply)
        path = common.resolve(accepted['path'])
        catalog = lifecycle.catalog_path(path)
        self.assertTrue(catalog.exists())
        original = path.read_bytes()
        path.unlink()
        with self.assertRaisesRegex(records.ValidationError, 'subject missing'):
            lifecycle.load_events(self.folder, self.folder / 'initial.json', self.h.ctx)
        common.write_json(draft, dict(reversed(common.read(draft).items())))
        lifecycle.record_event(self.folder / 'job.json', draft, question, reply)
        self.assertEqual(path.read_bytes(), original)
        path.with_suffix('.commit.json').unlink()
        with self.assertRaises(OSError):
            lifecycle.load_events(self.folder, self.folder / 'initial.json', self.h.ctx)
        lifecycle.record_event(self.folder / 'job.json', draft, question, reply)
        self.assertEqual(lifecycle.load_events(self.folder, self.folder / 'initial.json', self.h.ctx), [path])

    def test_same_input_recovers_interrupted_event_but_not_other_broken_events(self):
        self.h.closed_run()
        draft = self.identity_draft()
        question, reply = self.teacher_files()
        native = lifecycle.write_json
        def fail_commit(path, value, **kwargs):
            if path.name.endswith('.event.commit.json'):
                raise OSError('synthetic interruption before commit')
            return native(path, value, **kwargs)
        with patch.object(lifecycle, 'write_json', side_effect=fail_commit):
            with self.assertRaisesRegex(OSError, 'synthetic interruption'):
                lifecycle.record_event(self.folder / 'job.json', draft, question, reply)
        with self.assertRaises(OSError):
            lifecycle.load_events(self.folder, self.folder / 'initial.json', self.h.ctx)
        first = lifecycle.record_event(self.folder / 'job.json', draft, question, reply)
        second_draft = self.identity_draft('identity-2', supersedes='identity-1')
        second = lifecycle.record_event(self.folder / 'job.json', second_draft, question, reply)
        common.resolve(first['path']).with_suffix('.commit.json').unlink()
        before = common.resolve(second['path']).read_bytes()
        with self.assertRaises(OSError):
            lifecycle.record_event(self.folder / 'job.json', second_draft, question, reply)
        self.assertEqual(common.resolve(second['path']).read_bytes(), before)

    def test_supplement_reuses_old_notes_without_new_blind_claim(self):
        import runfiles
        self.h.accept_all()
        runfiles.select_clean(self.h.run)
        note = {'issue_id': 'n1', 'requirement_id': '2.result', 'observation': 'Synthetic specifically observed index typo'}
        job, rp, ap, receipt = self.h.review_drafts(self.folder, rid='review-B', note_issues=[note])
        audit = common.read(ap)
        audit['issues'] = [{'issue_id': 'old', 'requirement_id': '2.result', 'disposition': 'rejected',
            'finding_id': None, 'reason': 'Synthetic initially dismissed observation', 'note_issue_id': 'n1'}]
        audit['requirement_checks'][0]['issue_ids'] = ['old']
        common.write_json(ap, audit)
        runfiles.accept_review(job, rp, ap, receipt)
        initial = common.read(self.folder / 'initial.json')
        supplemental = review(initial, reviewer='review-B', review_id='review-B2', qids=['2'])
        supplemental['initial_record_sha256'] = common.sha(self.folder / 'initial.json')
        supplemental['images_viewed'] = initial['reading']['images_viewed']
        supplemental['additional_findings'] = [{'question_id': '2', **finding('new', 'new', units=0, kind='minor_note')}]
        rp2, ap2 = self.folder / 'supplement.draft.json', self.folder / 'supplement.audit.draft.json'
        common.write_json(rp2, supplemental)
        audit = self.h.audit('review-B', ['2'])
        audit['issues'] = [{'issue_id': 'new-issue', 'requirement_id': '2.result', 'disposition': 'error',
            'finding_id': 'new', 'rule_id': 'minor', 'reason': 'Synthetic reconsidered original observation', 'note_issue_id': 'n1'}]
        audit['requirement_checks'][0]['issue_ids'] = ['new-issue']
        common.write_json(ap2, audit)
        result = runfiles.accept_supplemental_review(job, rp2, ap2, receipt, prior_exposure=True)
        self.assertTrue(common.resolve(result['path']).exists())
        derived = common.read(self.folder / 'reviews/review-B2.notes.receipt.json')
        original = common.read(common.resolve(receipt))
        self.assertEqual(derived['notes_path'], original['notes_path'])
        self.assertTrue(derived['supplemental']['prior_exposure'])
        self.assertFalse((self.folder / 'reviews/review-B2.notes.json').exists())
        self.assertEqual(runfiles.scan(self.h.run)['submissions'][0]['state'], 'needs_zero_unit_review')

    def test_supplement_cannot_add_fact_absent_from_old_sealed_issues(self):
        import runfiles
        self.h.accept_all()
        job, rp, ap, receipt = self.h.review_drafts(self.folder, rid='review-B')
        runfiles.accept_review(job, rp, ap, receipt)
        initial = common.read(self.folder / 'initial.json')
        supplemental = review(initial, reviewer='review-B', review_id='review-B2', qids=['2'])
        supplemental['initial_record_sha256'] = common.sha(self.folder / 'initial.json')
        supplemental['images_viewed'] = initial['reading']['images_viewed']
        supplemental['additional_findings'] = [{'question_id': '2', **finding('new', 'new', units=0, kind='minor_note')}]
        rp2, ap2 = self.folder / 'bad-supplement.draft.json', self.folder / 'bad-supplement.audit.draft.json'
        common.write_json(rp2, supplemental)
        audit = self.h.audit('review-B', ['2'])
        audit['issues'] = [{'issue_id': 'new-issue', 'requirement_id': '2.result', 'disposition': 'error',
            'finding_id': 'new', 'rule_id': 'minor', 'reason': 'Synthetic newly noticed fact after exposure'}]
        audit['requirement_checks'][0]['issue_ids'] = ['new-issue']
        common.write_json(ap2, audit)
        original = common.resolve(receipt).read_bytes()
        with self.assertRaisesRegex(records.ValidationError, 'specifically observed'):
            runfiles.accept_supplemental_review(job, rp2, ap2, receipt, prior_exposure=True)
        self.assertEqual(common.resolve(receipt).read_bytes(), original)
        self.assertFalse((self.folder / 'reviews/review-B2.review.json').exists())
        self.assertFalse((self.folder / 'reviews/review-B2.notes.json').exists())
        with self.assertRaisesRegex(ValueError, 'disclose'):
            runfiles.accept_supplemental_review(job, rp2, ap2, receipt, prior_exposure=False)


if __name__ == '__main__':
    unittest.main()
