"""Synthetic contract regressions for the observed grading failure mechanisms."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from PIL import Image

from common import ROOT, rel, read, sha, write_json
import configuration
import quality
import records
from runfiles import validate_images
from test_records import fixture, finding


class QualityTest(unittest.TestCase):
    def setUp(self):
        (ROOT / 'tmp').mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=ROOT / 'tmp')
        self.folder = Path(self.temp.name).resolve()
        assert self.folder.is_relative_to(ROOT / 'tmp')
        self.config, self.initial = fixture()
        for n in (1, 2):
            Image.new('RGB', (10, 10), 'white').save(self.folder / f'p{n}.png')
        self.initial['reading']['images_viewed'] = [rel(self.folder / f'p{n}.png') for n in (1, 2)]
        for r in self.initial['reading']['regions']:
            r['image_path'] = rel(self.folder / f"p{r['page_no']}.png")
        rules = {q: {'substantive': {'units': 1, 'when': 'Synthetic substantive error'},
                     'minor': {'units': 0, 'when': 'Synthetic harmless typo'}} for q in self.config['question_ids']}
        self.spec = {'schema_version': '1.0', 'requirements': [
            {'requirement_id': q + '.result', 'question_id': q, 'required_output': 'Explicit synthetic result',
             'completion_criteria': 'Must finish the specified calculation', 'allowed_equivalents': []}
            for q in self.config['question_ids']], 'deduction_rules': rules}
        self.spec_path, self.ip = self.folder / 'spec.json', self.folder / 'initial.json'
        self.draft = {'author_id': self.initial['agent_id'], 'requirement_checks': [
            {'requirement_id': q + '.result', 'logic': 'valid', 'completion': 'complete',
             'reason': 'Synthetic declaration only', 'region_ids': ['region_' + q], 'issue_ids': []}
            for q in self.config['question_ids']], 'issues': [], 'causal_links': []}

    def tearDown(self):
        self.temp.cleanup()

    def validate(self):
        write_json(self.spec_path, self.spec)
        write_json(self.ip, self.initial)
        audit = quality.bind_audit(self.draft, self.ip, self.ip, self.spec_path, kind='initial')
        return quality.validate_audit(audit, self.ip, self.ip, self.spec_path, self.config)

    def issue(self, iid='i', fid='f', units=1):
        self.initial['questions'][0]['findings'].append(finding(fid, fid, units))
        self.draft['issues'].append({'issue_id': iid, 'requirement_id': '2.result', 'finding_id': fid,
            'disposition': 'error', 'rule_id': 'minor' if units == 0 else 'substantive', 'reason': 'Synthetic observed error'})
        self.draft['requirement_checks'][0]['issue_ids'].append(iid)

    def test_complete_clean_declarations_validate(self):
        self.validate()

    def test_mid_expression_not_complete_needs_an_issue(self):
        self.draft['requirement_checks'][0]['completion'] = 'incomplete'
        with self.assertRaisesRegex(records.ValidationError, 'accounted issue'):
            self.validate()

    def test_correct_last_line_does_not_clear_invalid_derivation(self):
        self.draft['requirement_checks'][0]['logic'] = 'invalid'
        with self.assertRaisesRegex(records.ValidationError, 'accounted issue'):
            self.validate()
        self.issue()
        self.validate()

    def test_observed_zero_unit_error_cannot_disappear(self):
        self.issue(units=0)
        self.initial['questions'][0]['findings'] = []
        with self.assertRaisesRegex(records.ValidationError, 'no formal finding'):
            self.validate()

    def test_formal_zero_unit_error_is_supported(self):
        self.issue(units=0)
        self.validate()

    def test_incomplete_work_cannot_be_cleared_by_rejecting_every_issue(self):
        self.draft['requirement_checks'][0].update(completion='incomplete', issue_ids=['i'])
        self.draft['issues'] = [{'issue_id': 'i', 'requirement_id': '2.result', 'finding_id': None,
                               'disposition': 'rejected', 'reason': 'Synthetic inconsistent rejection'}]
        with self.assertRaisesRegex(records.ValidationError, 'rejected issues alone'):
            self.validate()

    def test_same_error_label_is_not_a_causal_chain(self):
        self.issue('a', 'a')
        self.issue('b', 'b')
        for f in self.initial['questions'][0]['findings']:
            f['root_cause_id'] = 'same-label'
        with self.assertRaisesRegex(records.ValidationError, 'explicit dependency chain'):
            self.validate()

    def test_explicit_actual_use_chain_is_accepted(self):
        self.issue('a', 'a')
        self.issue('b', 'b')
        for f in self.initial['questions'][0]['findings']:
            f['root_cause_id'] = 'shared-intermediate'
        self.draft['causal_links'] = [{'upstream': 'a', 'downstream': 'b', 'used_expression': 'c_wrong substituted here',
             'reason': 'Synthetic direct substitution, not independent recalculation',
             'correction_check': 'Replacing c fixes all downstream arithmetic', 'region_ids': ['region_2']}]
        self.validate()

    def test_independent_requirements_cannot_share_one_finding(self):
        self.issue()
        r = deepcopy(self.spec['requirements'][0]);r['requirement_id'] = '2.other-result'
        self.spec['requirements'].append(r)
        c = deepcopy(self.draft['requirement_checks'][0]);c['requirement_id'] = r['requirement_id'];c['issue_ids'] = ['other']
        self.draft['requirement_checks'].append(c)
        self.draft['issues'].append({'issue_id': 'other', 'requirement_id': r['requirement_id'], 'finding_id': 'f',
              'disposition': 'error', 'rule_id': 'substantive', 'reason': 'Independent second calculation'})
        with self.assertRaisesRegex(records.ValidationError, 'cannot bundle'):
            self.validate()

    def test_question_specific_units_must_match_rule(self):
        self.issue()
        self.spec['deduction_rules']['2']['substantive']['units'] = 2
        with self.assertRaisesRegex(records.ValidationError, 'selected question rule'):
            self.validate()

    def test_course_profile_requires_assignment_specific_policy(self):
        profile = read(ROOT / '判卷指南/课程/随机过程/scoring.json')
        with self.assertRaisesRegex(ValueError, 'initial_score'):
            configuration.effective({'question_ids': ['A']}, profile)

    def test_question_override_resolves_without_changing_course_profile(self):
        profile = read(ROOT / '判卷指南/课程/随机过程/scoring.json')
        original = deepcopy(profile)
        spec = {'question_ids': ['A', 'B'], 'scoring': {'initial_score': '10', 'floor_score': '0',
                'partial_missing_units': 1, 'missing_units': 3}, 'question_overrides': {
                    'B': {'max_units': 2, 'missing_units': 2, 'deduction_rules': {'substantive': {'units': 2, 'when': 'Explicit B override'}}}}}
        scoring, _, grading = configuration.effective(spec, profile)
        self.assertEqual(scoring['question_rules']['A']['max_units'], 3)
        self.assertEqual(scoring['question_rules']['B']['max_units'], 2)
        self.assertEqual(grading['deduction_rules']['B']['substantive']['units'], 2)
        self.assertEqual(profile, original)

    def test_uncertainty_cannot_be_lost_in_sidecar(self):
        self.draft['issues'] = [{'issue_id': 'u', 'requirement_id': '2.result', 'finding_id': None,
              'disposition': 'uncertain', 'reason': 'Unresolved recognition', 'uncertainty_id': 'u'}]
        self.draft['requirement_checks'][0].update(logic='uncertain', issue_ids=['u'])
        with self.assertRaisesRegex(records.ValidationError, 'unresolved uncertainty'):
            self.validate()

    def test_whole_submission_requires_canonical_full_page_images(self):
        with self.assertRaisesRegex(ValueError, 'every canonical page'):
            validate_images(self.folder, [rel(self.folder / 'p1.png')], 2)

    def test_viewed_image_must_belong_to_this_submission(self):
        other = self.folder / 'other-submission'
        other.mkdir()
        with self.assertRaisesRegex(ValueError, 'this submission'):
            validate_images(other, [rel(self.folder / 'p1.png')])


if __name__ == '__main__':
    unittest.main(verbosity=2)
