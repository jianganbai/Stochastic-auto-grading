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
        result = stewardship.open_policy_case(self.run, self.case())
        original = common.resolve(result['path']).read_bytes()
        stewardship.open_policy_case(self.run, self.case())
        self.assertEqual(original, common.resolve(result['path']).read_bytes())
        changed = self.case(); changed['context'] += ' changed'
        with self.assertRaisesRegex(ValueError, 'immutable'):
            stewardship.open_policy_case(self.run, changed)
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
        stewardship.resolve_policy_case(self.run, newer, question, reply)
        state = stewardship.policy_state(self.run, 's-two')
        self.assertEqual(state['patterns'][0]['resolution_id'], 'resolution-two')
        reply.write_text('Changed reply', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'dependency changed'):
            stewardship.policy_state(self.run)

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
        result = stewardship.record_improvement(self.run, record)
        self.assertTrue(common.resolve(result['path']).exists())
        original = common.resolve(result['path']).read_bytes()
        stewardship.record_improvement(self.run, record)
        self.assertEqual(original, common.resolve(result['path']).read_bytes())
        public = common.read(common.resolve(result['public_case_path']))
        self.assertNotIn('PRIVATE', json.dumps(public))
        self.assertNotIn('evidence_paths', public)
        self.assertEqual(public['source_event_sha256'], common.sha(common.resolve(result['path'])))
        follow = deepcopy(record); follow.update(event_id='followup-2', supersedes='observation-1', status='investigating')
        stewardship.record_improvement(self.run, follow)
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
