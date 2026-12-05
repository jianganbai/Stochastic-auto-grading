"""Synthetic policy/improvement persistence; no real grading or human replies."""
from contextlib import ExitStack
from copy import deepcopy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import common
import evidence
import stewardship


class StewardshipTest(unittest.TestCase):
    def setUp(self):
        (common.ROOT / 'tmp').mkdir(exist_ok=True)
        temporary = tempfile.TemporaryDirectory(dir=common.ROOT / 'tmp')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.run = self.root / '批阅运行/synthetic-policy/run-1'
        self.run.mkdir(parents=True)
        self.scope = self.run / 'run_scope.json'
        self.assignment = self.run / 'snapshot/assignment.json'
        self.spec = self.run / 'snapshot/grading_spec.json'
        self.snapshot = self.run / 'snapshot_manifest.json'
        for path, value in [(self.scope, {'synthetic': True}),
                            (self.assignment, {'assignment_id': 'synthetic-policy'}),
                            (self.spec, {'requirements': [{'requirement_id': 'A.result', 'question_id': 'A'}],
                                         'deduction_rules': {'A': {'substantive': {'units': 1}}}}),
                            (self.snapshot, {'materials': []})]:
            common.write_json(path, value)
        self.ctx = SimpleNamespace(assignment={'assignment_id': 'synthetic-policy',
                    'question_ids': ['A', 'B'], 'scoring': {'unit_value': '0.5'}},
                    config_sha256=common.sha(self.assignment))
        self.entries, self.jobs = [], {}
        for sid in ('s-one', 's-two'):
            folder = self.run / 'submissions' / sid
            folder.mkdir(parents=True)
            source = self.root / (sid + '.txt')
            source.write_text('SYNTHETIC SOURCE ONLY ' + sid, encoding='utf-8')
            source_record = {'path': source.relative_to(self.root).as_posix(), 'sha256': common.sha(source)}
            roles = folder / 'roles.md'
            roles.write_text('## 单份初判\nRead source images.\n## 独立复核（两次交付）\nSeal notes before comparison.\n## 输出与验看\nNo grading.', encoding='utf-8')
            problem = folder / 'problem.txt'
            problem.write_text('Synthetic question only', encoding='utf-8')
            job = {'submission_id': sid, 'page_count': 2, 'source': source_record,
                   'output_dir': folder.relative_to(self.root).as_posix(),
                   'role_spec_path': roles.relative_to(self.root).as_posix(),
                   'problem_path': problem.relative_to(self.root).as_posix()}
            common.write_json(folder / 'job.json', job)
            common.write_json(folder / 'source.json', source_record)
            self.entries.append({'submission_id': sid, 'source_path': source_record['path'],
                                 'source_sha256': source_record['sha256'], 'output_dir': job['output_dir']})
            self.jobs[str((folder / 'job.json').resolve())] = job
            images = []
            for number in (1, 2):
                image = folder / 'pages' / f'page-{number:04}.png'
                image.parent.mkdir(exist_ok=True)
                # Only opaque evidence bytes for persistence tests. No claim of
                # valid rendering, actual image receipt or mathematical review.
                image.write_bytes(b'synthetic image bytes ' + str(number).encode())
                images.append(image)
            common.write_json(folder / 'pages/prepared.json',
                              {'files': {p.relative_to(self.root).as_posix(): common.sha(p) for p in images}})
        patches = ExitStack()
        self.addCleanup(patches.close)
        patches.enter_context(patch.object(common, 'ROOT', self.root))
        patches.enter_context(patch.object(stewardship, '_load_run', return_value=(self.run, self.ctx, self.entries)))
        def load_job(path):
            return self.jobs[str(common.resolve(path))], self.run, self.ctx
        patches.enter_context(patch.object(stewardship, '_load_job', side_effect=load_job))

    def case(self, case_id='case-one'):
        return {'case_id': case_id, 'author_id': 'synthetic-reader', 'question_ids': ['A'],
                'affected_submission_ids': ['s-one'], 'context': 'PRIVATE observed derivation only',
                'question': 'Synthetic policy: is this gap substantive?',
                'options': ['Count one unit', 'Count zero units'], 'evidence_paths': []}

    def resolution(self, rid='resolution-one', *, supersedes=None, general=False):
        record = {'resolution_id': rid, 'case_id': 'case-one', 'author_id': 'synthetic-controller',
                  'scope_kind': 'general' if general else 'case',
                  'applicability': 'Only the expressly described synthetic premise',
                  'outcome': 'The explicit missing premise is substantive', 'deduction_units': 1,
                  'paired_examples': {
                      'deduct': {'facts': 'Premise absent and needed', 'reason': 'Conclusion uses that premise', 'deduction_units': 1},
                      'no_deduct': {'facts': 'Premise supplied by an applicable theorem', 'reason': 'Legitimate concise justification', 'deduction_units': 0}},
                  'supersedes': supersedes}
        if general:
            record.update(generalization_authorized=True, anonymized=True, blind_safe=True)
        return record

    def reply_files(self):
        question, reply = self.root / 'question.txt', self.root / 'reply.txt'
        question.write_text(self.case()['question'], encoding='utf-8')
        reply.write_text('SYNTHETIC reply fixture, not a real teacher: adopt the stated boundary.', encoding='utf-8')
        return question, reply

    def test_pending_question_blocks_only_explicit_affected_subject(self):
        result = stewardship.open_policy_case(self.run, self.case())
        self.assertEqual(result['external_messages_sent'], 0)
        state = stewardship.policy_state(self.run, 's-one')
        self.assertEqual([r['case_id'] for r in state['pending']], ['case-one'])
        self.assertEqual(state['patterns'], [])
        self.assertIn(common.resolve(result['path']), state['dependencies'])
        self.assertEqual(stewardship.policy_state(self.run, 's-two')['pending'], [])
        self.assertEqual(stewardship.policy_state(self.run, 's-two')['dependencies'], [])
        with self.assertRaisesRegex(ValueError, 'unknown policy subject'):
            stewardship.policy_state(self.run, 'unknown')

    def test_policy_case_retry_is_immutable_and_source_bound(self):
        path = self.root / 'policy-evidence.txt'
        path.write_bytes(b'Synthetic note accompanying this policy case')
        original_evidence = path.read_bytes()
        draft = self.case()
        draft['evidence_paths'] = [common.rel(path)]
        result = stewardship.open_policy_case(self.run, draft)
        original = common.resolve(result['path']).read_bytes()
        stewardship.open_policy_case(self.run, draft)
        self.assertEqual(original, common.resolve(result['path']).read_bytes())
        case = common.read(common.resolve(result['path']))
        captured, = case['evidence_paths']
        self.assertEqual(case['evidence_sources'], {common.rel(path): captured})
        self.assertEqual(common.resolve(captured).parent, self.run / 'evidence' / 'sha256')
        self.assertEqual(common.resolve(captured).read_bytes(), original_evidence)
        self.assertEqual(case['bindings'][captured], common.sha(common.resolve(captured)))
        self.assertNotIn(common.rel(path), case['bindings'])
        changed = {**draft, 'context': draft['context'] + ' changed'}
        with self.assertRaisesRegex(ValueError, 'immutable'):
            stewardship.open_policy_case(self.run, changed)
        path.write_bytes(b'Supplemental note edited after capture')
        self.assertEqual(stewardship.policy_state(self.run)['pending'], [case])
        common.resolve(self.entries[0]['source_path']).write_text('changed source', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'dependency changed'):
            stewardship.policy_state(self.run)

    def test_unanswered_or_empty_reply_is_never_agreement(self):
        stewardship.open_policy_case(self.run, self.case())
        question, reply = self.reply_files()
        reply.write_text('   ', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'actual teacher reply'):
            stewardship.resolve_policy_case(self.run, self.resolution(), question, reply)
        self.assertEqual(len(stewardship.policy_state(self.run)['pending']), 1)
        self.assertEqual(list((self.run / 'policy_cases/case-one/resolutions').glob('*.json')), [])

    def test_interrupted_or_missing_registered_case_blocks_state(self):
        result = stewardship.open_policy_case(self.run, self.case())
        path = common.resolve(result['path'])
        saved = path.read_bytes()
        path.unlink()
        with self.assertRaisesRegex(ValueError, 'registration incomplete'):
            stewardship.policy_state(self.run)
        stewardship.open_policy_case(self.run, self.case())
        self.assertEqual(path.read_bytes(), saved)
        self.assertEqual(len(stewardship.policy_state(self.run)['pending']), 1)

    def test_case_resolution_does_not_become_general_policy(self):
        stewardship.open_policy_case(self.run, self.case())
        question, reply = self.reply_files()
        result = stewardship.resolve_policy_case(self.run, self.resolution(), question, reply)
        stewardship.resolve_policy_case(self.run, self.resolution(), question, reply)
        self.assertEqual(result['state'], 'resolved')
        self.assertEqual(stewardship.policy_state(self.run, 's-one')['pending'], [])
        self.assertEqual(len(stewardship.policy_state(self.run, 's-one')['patterns']), 1)
        self.assertEqual(stewardship.policy_state(self.run, 's-two')['patterns'], [])
        self.assertEqual(stewardship.policy_state(self.run, 's-two')['dependencies'], [])
        broadened = self.resolution('resolution-two', supersedes='resolution-one', general=True)
        broadened.pop('generalization_authorized')
        with self.assertRaisesRegex(ValueError, 'explicit authorization'):
            stewardship.resolve_policy_case(self.run, broadened, question, reply)

    def test_resolution_chain_requires_explicit_current_version(self):
        stewardship.open_policy_case(self.run, self.case())
        question, reply = self.reply_files()
        stewardship.resolve_policy_case(self.run, self.resolution(), question, reply)
        with self.assertRaisesRegex(ValueError, 'current version'):
            stewardship.resolve_policy_case(self.run, self.resolution('bad-branch'), question, reply)
        newer = self.resolution('resolution-two', supersedes='resolution-one', general=True)
        saved = stewardship.resolve_policy_case(self.run, newer, question, reply)
        saved = common.read(common.resolve(saved['path']))
        state = stewardship.policy_state(self.run, 's-two')
        self.assertEqual(state['patterns'][0]['resolution_id'], 'resolution-two')
        self.assertEqual(saved['evidence_sources'][common.rel(reply)], saved['reply_path'])
        question.unlink()
        reply.write_text('Changed reply', encoding='utf-8')
        self.assertEqual(stewardship.policy_state(self.run, 's-two'), state)
        common.resolve(saved['reply_path']).write_text('Changed captured reply', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'dependency changed'):
            stewardship.policy_state(self.run)

    def test_explicit_capture_paths_survive_deleted_working_evidence(self):
        question, reply = self.reply_files()
        question_snap = evidence.capture(self.run, question)
        reply_snap = evidence.capture(self.run, reply)
        originals = (question, reply)
        for path in originals:
            path.unlink()
        case = self.case()
        case['evidence_paths'] = [question_snap['path']]
        opened = stewardship.open_policy_case(self.run, case)
        value = common.read(common.resolve(opened['path']))
        self.assertEqual(value['evidence_paths'], [question_snap['path']])
        saved = stewardship.resolve_policy_case(self.run, self.resolution(), question_snap['path'], reply_snap['path'])
        result = common.read(common.resolve(saved['path']))
        self.assertEqual(result['question_path'], question_snap['path'])
        self.assertEqual(result['reply_path'], reply_snap['path'])
        self.assertEqual(result['bindings'][reply_snap['path']], reply_snap['sha256'])
        self.assertTrue(all(common.rel(path) not in result['bindings'] for path in originals))

    def test_inherited_general_pattern_requires_exact_general_replacement(self):
        prior = {**self.resolution(general=True), 'question_ids': ['A'],
                 'affected_submission_ids': [], 'authority': 'teacher'}
        inherited = self.run / 'snapshot/inherited-general-policy.json'
        original_evidence = inherited.parent / 'inherited-policy-sources/synthetic-teacher-reply.txt'
        common.write_bytes(original_evidence, b'Explicit synthetic reply for a general boundary')
        bindings = common.binding([original_evidence])
        common.write_json(inherited, {'kind': 'inherited_general_policy', 'schema_version': '1.0',
            'patterns': [prior], 'bindings': bindings})
        common.write_json(self.snapshot, {'materials': [], 'frozen_files': {**bindings, **common.binding([inherited])}})
        draft = self.case('replacement')
        draft['supersedes_inherited'] = {'case_id': prior['case_id'], 'resolution_id': 'unknown'}
        with self.assertRaisesRegex(ValueError, 'exact version'):
            stewardship.open_policy_case(self.run, draft)
        draft['supersedes_inherited']['resolution_id'] = prior['resolution_id']
        stewardship.open_policy_case(self.run, draft)
        current = stewardship.policy_state(self.run, 's-one')
        self.assertEqual(current['patterns'], [prior])
        self.assertEqual([case['case_id'] for case in current['pending']], ['replacement'])
        self.assertIn(common.rel(original_evidence), current['global_bindings'])

        question, reply = self.reply_files()
        scoped = {**self.resolution('scoped-resolution'), 'case_id': 'replacement'}
        stewardship.resolve_policy_case(self.run, scoped, question, reply)
        self.assertEqual(stewardship.policy_state(self.run, 's-two')['patterns'], [prior])
        general = {**self.resolution('general-resolution', supersedes='scoped-resolution', general=True),
                   'case_id': 'replacement'}
        stewardship.resolve_policy_case(self.run, general, question, reply)
        current = stewardship.policy_state(self.run, 's-two')
        self.assertEqual([p['resolution_id'] for p in current['patterns']], ['general-resolution'])
        self.assertEqual(current['patterns'][0]['supersedes_inherited'], draft['supersedes_inherited'])
        packet_path = stewardship.build_worker_packet(self.run / 'submissions/s-two/job.json', 'blind_review')['packet']
        packet = common.read(common.resolve(packet_path))
        self.assertEqual([p['resolution_id'] for p in packet['general_patterns']], ['general-resolution'])
        self.assertNotIn(draft['context'], json.dumps(packet))

    def improvement(self):
        return {'improvement_id': 'text-rendering', 'event_id': 'observation-1',
                'author_id': 'synthetic-reader', 'stage': 'feedback', 'summary': 'Synthetic wording gap',
                'context': 'PRIVATE source context', 'steps': ['Render the synthetic zero-unit group'],
                'expected': 'Neutral same-root wording', 'actual': 'A positive deduction is implied',
                'impact': 'Student-facing contradiction', 'workaround': 'Preserve and revise presentation only',
                'suggestion': 'Use reason-aware neutral wording', 'status': 'open',
                'evidence_paths': [], 'supersedes': None,
                'public_case': {'title': 'Zero-unit group wording', 'context': 'An anonymized synthetic group',
                    'steps': ['Render the synthetic zero-unit group'], 'expected': 'Neutral wording',
                    'actual': 'Positive deduction wording', 'suggestion': 'Use neutral wording', 'anonymized': True}}

    def test_improvement_is_saved_now_with_separate_anonymous_case(self):
        record = self.improvement()
        source = self.root / 'private-improvement-evidence.txt'
        source.write_bytes(b'Private synthetic evidence, first observation')
        record['evidence_paths'] = [common.rel(source)]
        result = stewardship.record_improvement(self.run, record)
        path = common.resolve(result['path'])
        original = path.read_bytes()
        stored = common.read(path)
        private_evidence, = stored['evidence_paths']
        self.assertEqual(stored['evidence_sources'][common.rel(source)], private_evidence)
        self.assertEqual(common.resolve(private_evidence).read_bytes(), source.read_bytes())
        stewardship.record_improvement(self.run, record)
        self.assertEqual(original, path.read_bytes())
        public = common.read(common.resolve(result['public_case_path']))
        self.assertNotIn('PRIVATE', json.dumps(public))
        self.assertNotIn('evidence_paths', public)
        self.assertNotIn(common.rel(source), json.dumps(public))
        self.assertNotIn(private_evidence, json.dumps(public))
        self.assertEqual(public['source_event_sha256'], common.sha(path))
        source.write_bytes(b'Private synthetic evidence, later observation')
        follow = deepcopy(record); follow.update(event_id='followup-2', supersedes='observation-1', status='investigating')
        result = stewardship.record_improvement(self.run, follow)
        later = common.read(common.resolve(result['path']))
        later_evidence, = later['evidence_paths']
        self.assertNotEqual(later_evidence, private_evidence)
        self.assertEqual(common.resolve(later_evidence).read_bytes(), source.read_bytes())
        self.assertEqual(common.sha(common.resolve(private_evidence)), stored['bindings'][private_evidence])
        branch = deepcopy(record); branch['event_id'] = 'branch-3'
        with self.assertRaisesRegex(ValueError, 'current version'):
            stewardship.record_improvement(self.run, branch)

    def test_blind_packet_excludes_case_observations_and_prior_grades(self):
        stewardship.open_policy_case(self.run, self.case())
        folder = self.run / 'submissions/s-one'
        common.write_json(folder / 'initial.json', {'secret_initial_finding': True, 'confirmed_score': 7})
        result = stewardship.build_worker_packet(folder / 'job.json', 'blind_review')
        packet = common.read(common.resolve(result['packet']))
        serialized = json.dumps(packet)
        self.assertNotIn('PRIVATE observed', serialized)
        self.assertNotIn('confirmed_score', serialized)
        self.assertNotIn('secret_initial_finding', serialized)
        self.assertNotIn(common.rel(folder / 'initial.json'), packet['bindings'])
        self.assertEqual(len(packet['source_pages']), 2)
        self.assertEqual(packet['general_patterns'], [])
        first_path = result['packet']
        question, reply = self.reply_files()
        stewardship.resolve_policy_case(self.run, self.resolution(general=True), question, reply)
        newer = stewardship.build_worker_packet(folder / 'job.json', 'review')
        self.assertNotEqual(first_path, newer['packet'])
        self.assertTrue(common.resolve(first_path).exists())
        self.assertEqual(newer['general_patterns'], 1)
        self.assertEqual(newer['pending_policy_gates'], 0)

    def test_changed_case_scope_or_missing_counterexample_is_rejected(self):
        invalid = self.case(); invalid['question_ids'] = ['not-configured']
        with self.assertRaisesRegex(ValueError, 'outside frozen'):
            stewardship.open_policy_case(self.run, invalid)
        stewardship.open_policy_case(self.run, self.case())
        question, reply = self.reply_files()
        bad = self.resolution(); bad['paired_examples'].pop('no_deduct')
        with self.assertRaisesRegex(ValueError, 'deduct and no_deduct'):
            stewardship.resolve_policy_case(self.run, bad, question, reply)
        question.write_text('A different question', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'match opened'):
            stewardship.resolve_policy_case(self.run, self.resolution(), question, reply)

    def test_blind_page_manifest_cannot_smuggle_grading_files(self):
        folder = self.run / 'submissions/s-one'
        secret = folder / 'initial.json'
        common.write_json(secret, {'confirmed_score': 7})
        prepared_path = folder / 'pages/prepared.json'
        prepared = common.read(prepared_path)
        prepared['files'][common.rel(secret)] = common.sha(secret)
        common.write_json(prepared_path, prepared)
        with self.assertRaisesRegex(ValueError, 'non-source or noncanonical'):
            stewardship.build_worker_packet(folder / 'job.json', 'blind_review')


if __name__ == '__main__':
    unittest.main()
