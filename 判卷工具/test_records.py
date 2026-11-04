"""Synthetic contract tests only; no student files or generated artifacts."""

from copy import deepcopy
from decimal import Decimal
import json
import hashlib
from pathlib import Path
import unittest
from unittest.mock import patch

import records


ASSIGNMENT = Path(__file__).resolve().parent / "tests" / "fixtures" / "assignment.json"


def fixture():
    config = json.loads(ASSIGNMENT.read_text(encoding="utf-8-sig"))
    ctx = records.load_config(config)
    regions, questions = [], []
    for index, qid in enumerate(config["question_ids"]):
        rid = "region_" + qid
        page = 1 + index // 3
        regions.append({"region_id": rid, "page_no": page,
            "bbox_norm": [0.1, 0.1, 0.9, 0.3], "validity": "active", "role": "solution",
            "reading_order": index, "replaces": [], "image_path": f"synthetic-page-{page}.png", "note": "Synthetic evidence only."})
        questions.append({"question_id": qid, "answer_state": "present", "reading_state": "clear",
            "region_ids": [rid], "coverage_checked_pages": [1, 2], "method_summary": "Synthetic method.",
            "observations": [{"region_id": rid, "verbatim": "Synthetic observation.", "uncertain": False, "alternatives": []}],
            "findings": [], "uncertainties": [], "question_review_state": "pending", "final_units": None})
    initial = {"schema_version": "1.0", "assignment_id": config["assignment_id"],
        "run_id": "SYNTHETIC_RUN", "submission_id": "SYNTHETIC_SUBMISSION", "stage": "initial",
        "source": {"path": "SYNTHETIC_ONLY.pdf", "sha256": "1" * 64},
        "config_sha256": ctx.config_sha256, "rubric_sha256": config["rubric"]["sha256"],
        "agent_id": "initial_reader", "identity": {"student_id": "SYNTHETIC_ID", "name": "SYNTHETIC_NAME", "status": "confirmed"},
        "reading": {"page_count": 2, "pages_viewed": [1, 2], "images_viewed": ["synthetic-page-1.png", "synthetic-page-2.png"], "regions": regions},
        "questions": questions, "release": {"state": "pending", "score": None, "deduction_units": None,
        "review_records": [], "feedback_pdf": None, "annotated_pdf": None}}
    return config, initial


def finding(fid, root, units=1, qid="2", kind="mathematical_error"):
    return {"finding_id": fid, "root_cause_id": root, "kind": kind,
        "region_ids": [] if kind == "missing_question" else ["region_" + qid],
        "description": "Synthetic finding " + fid, "impact": "Synthetic impact.", "correction": "Synthetic correction.",
        "proposed_units": units, "applied_units": None, "applied_reason": None,
        "review_state": "unreviewed", "review_record_path": None}


def review(initial, *, reviewer="reviewer_B", review_id="review_B", qids=None):
    qids = qids or [q["question_id"] for q in initial["questions"]]
    return {"schema_version": "1.0", "assignment_id": initial["assignment_id"],
        "run_id": initial["run_id"], "submission_id": initial["submission_id"], "review_id": review_id,
        "reviewer_agent_id": reviewer, "initial_record_sha256": records.canonical_sha256(initial),
        "source_sha256": initial["source"]["sha256"], "config_sha256": initial["config_sha256"],
        "rubric_sha256": initial["rubric_sha256"], "questions_reviewed": qids,
        "images_viewed": ["synthetic-page-1.png", "synthetic-page-2.png"],
        "independent_observations": ["Synthetic independent observation only."],
        "finding_decisions": [{"finding_id": f["finding_id"], "decision": "confirmed",
            "reason": "Synthetic independent confirmation.", "evidence_region_ids": f["region_ids"]}
            for q in initial["questions"] if q["question_id"] in qids for f in q["findings"]],
        "question_checks": [{"question_id": qid, "decision": "passed", "comment": "Synthetic full-question check."} for qid in qids],
        "additional_findings": []}


def adjudication(initial, decisions):
    source = review(initial)
    keys = ["assignment_id", "run_id", "submission_id", "initial_record_sha256", "source_sha256", "config_sha256", "rubric_sha256"]
    return {**{k: source[k] for k in keys}, "decisions": decisions}


class RecordsTest(unittest.TestCase):
    def test_root_max_then_cap_and_no_mutation(self):
        config, initial = fixture()
        initial["questions"][0]["findings"] = [finding("a", "root1", 1), finding("b", "root1", 2), finding("c", "root2", 2), finding("d", "root3", 1)]
        original = deepcopy(initial)
        rev = review(initial)
        final = records.finalize_record(initial, [rev], None, config)
        q = final["questions"][0]
        self.assertEqual(q["final_units"], 3)
        self.assertEqual([f["applied_units"] for f in q["findings"]], [0, 2, 1, 0])
        self.assertIn("same root", q["findings"][0]["applied_reason"])
        self.assertEqual(final["release"]["score"], "8.5")
        self.assertEqual(initial, original)
        self.assertEqual(records.finalize_record(initial, [rev], None, config), final)
        records.validate_record(final, config, initial=initial, reviews=[rev])

    def test_missing_takes_precedence_and_requires_every_page(self):
        config, initial = fixture()
        q = initial["questions"][0]
        q["answer_state"] = "missing_candidate"
        q["findings"] = [finding("a_missing", "missing", 1, kind="missing_question"), finding("b_other", "other", 2)]
        final = records.finalize_record(initial, [review(initial)], None, config)
        q = final["questions"][0]
        self.assertEqual(q["answer_state"], "missing_confirmed")
        self.assertEqual(q["final_units"], 3)
        self.assertEqual([f["applied_units"] for f in q["findings"]], [3, 0])
        initial["questions"][0]["coverage_checked_pages"] = [1]
        pending = records.finalize_record(initial, [review(initial)], None, config)
        self.assertIsNone(pending["release"]["score"])
        initial["questions"][0]["answer_state"] = "missing_confirmed"
        with self.assertRaisesRegex(records.ValidationError, "all-page"):
            records.finalize_record(initial, [review(initial)], None, config)

    def test_no_deduction_still_requires_full_calibration_review(self):
        config, initial = fixture()
        partial = review(initial, qids=["2", "5", "6"])
        final = records.finalize_record(initial, [partial], None, config)
        self.assertEqual(final["release"]["state"], "needs_human")
        self.assertIsNone(final["release"]["score"])
        self.assertIsNone(final["release"]["deduction_units"])

    def test_unreviewed_and_conflicting_deductions_are_pending_rejected_is_zero(self):
        config, initial = fixture()
        initial["questions"][0]["findings"] = [finding("a", "root1")]
        first = review(initial)
        first["finding_decisions"] = []
        final = records.finalize_record(initial, [first], None, config)
        self.assertIsNone(final["release"]["score"])
        first = review(initial)
        second = review(initial, reviewer="reviewer_C", review_id="review_C")
        second["finding_decisions"][0]["decision"] = "rejected"
        final = records.finalize_record(initial, [first, second], None, config)
        self.assertIsNone(final["release"]["score"])
        final = records.finalize_record(initial, [second], None, config)
        self.assertEqual(final["release"]["score"], "10.0")
        self.assertEqual(final["questions"][0]["findings"][0]["applied_units"], 0)

    def test_hashes_author_and_rule_version_bindings(self):
        config, initial = fixture()
        for key in ("initial_record_sha256", "source_sha256", "config_sha256", "rubric_sha256"):
            with self.subTest(binding=key):
                rev = review(initial)
                rev[key] = "f" * 64
                with self.assertRaisesRegex(records.ValidationError, "binding mismatch"):
                    records.finalize_record(initial, [rev], None, config)
        rev = review(initial, reviewer=initial["agent_id"])
        with self.assertRaisesRegex(records.ValidationError, "own record"):
            records.finalize_record(initial, [rev], None, config)
        new_config = deepcopy(config)
        new_config["assignment_version"] = "2.0"
        with self.assertRaisesRegex(records.ValidationError, "rule version changed"):
            records.finalize_record(initial, [review(initial)], None, new_config)

    def test_initial_path_hash_binds_exact_bytes_not_canonical_dict(self):
        config, initial = fixture()
        raw = (json.dumps(initial, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        rev = review(initial)
        with patch.object(Path, "read_bytes", return_value=raw):
            with self.assertRaisesRegex(records.ValidationError, "initial_record_sha256 binding mismatch"):
                records.finalize_record("synthetic-initial.json", [rev], None, config)
            rev["initial_record_sha256"] = hashlib.sha256(raw).hexdigest()
            final = records.finalize_record("synthetic-initial.json", [rev], None, config)
        self.assertEqual(final["release"]["state"], "ready")

    def test_rejected_missing_finding_does_not_reappear_as_implicit_deduction(self):
        config, initial = fixture()
        initial["questions"][0]["answer_state"] = "missing_confirmed"
        initial["questions"][0]["findings"] = [finding("missing", "root", kind="missing_question")]
        rev = review(initial)
        rev["finding_decisions"][0]["decision"] = "rejected"
        final = records.finalize_record(initial, [rev], None, config)
        self.assertIsNone(final["release"]["score"])
        self.assertEqual(final["questions"][0]["findings"][0]["applied_units"], 0)

    def test_duplicate_finding_ids_are_rejected_across_records(self):
        config, initial = fixture()
        initial["questions"][0]["findings"] = [finding("duplicate", "a"), finding("duplicate", "b")]
        with self.assertRaisesRegex(records.ValidationError, "duplicate finding_id"):
            records.finalize_record(initial, [review(initial)], None, config)
        initial["questions"][0]["findings"] = [finding("duplicate", "a")]
        rev = review(initial)
        rev["additional_findings"] = [{"question_id": "2", **finding("duplicate", "b")}]
        with self.assertRaisesRegex(records.ValidationError, "duplicate finding_id"):
            records.finalize_record(initial, [rev], None, config)

    def test_additional_finding_needs_another_person(self):
        config, initial = fixture()
        first = review(initial)
        first["additional_findings"] = [{"question_id": "2", **finding("new", "newroot")}]
        final = records.finalize_record(initial, [first], None, config)
        self.assertIsNone(final["release"]["score"])
        second = review(initial, reviewer="reviewer_C", review_id="review_C")
        second["finding_decisions"] = [{"finding_id": "new", "decision": "confirmed", "reason": "Independent synthetic confirmation.", "evidence_region_ids": ["region_2"]}]
        final = records.finalize_record(initial, [first, second], None, config)
        self.assertEqual(final["release"]["score"], "9.5")
        second["reviewer_agent_id"] = first["reviewer_agent_id"]
        with self.assertRaisesRegex(records.ValidationError, "own finding"):
            records.finalize_record(initial, [first, second], None, config)

    def test_deleted_evidence_and_unresolved_uncertainty_block_score(self):
        config, initial = fixture()
        initial["questions"][0]["findings"] = [finding("a", "root1")]
        initial["reading"]["regions"][0]["validity"] = "deleted"
        final = records.finalize_record(initial, [review(initial)], None, config)
        self.assertIsNone(final["release"]["score"])
        config, initial = fixture()
        initial["questions"][0]["uncertainties"] = [{"uncertainty_id": "u", "kind": "policy", "description": "Synthetic boundary.", "region_ids": [], "score_relevant": True, "resolved": False, "resolution": None}]
        rev = review(initial)
        self.assertIsNone(records.finalize_record(initial, [rev], None, config)["release"]["score"])
        ruling = adjudication(initial, [{"target": "uncertainty", "target_id": "u", "decision": "resolved", "actor_id": "teacher", "authority": "teacher", "reason": "Explicit synthetic teacher decision."}])
        self.assertEqual(records.finalize_record(initial, [rev], ruling, config)["release"]["state"], "ready")

    def test_decimal_scoring_and_alternate_cascade_are_parameterized(self):
        config, initial = fixture()
        config["scoring"]["unit_value"] = "0.1"
        config["scoring"]["cascade_policy"] = "each_independent_finding"
        initial["config_sha256"] = records.canonical_sha256(config)
        initial["questions"][0]["findings"] = [finding("a", "same", 1), finding("b", "same", 1), finding("c", "same", 1)]
        final = records.finalize_record(initial, [review(initial)], None, config)
        self.assertEqual(final["release"]["score"], "9.7")
        self.assertEqual(records.score_total(config, {qid: 0 for qid in config["question_ids"]}), Decimal("10.0"))

    def test_explicit_reading_sufficiency_preserves_uncertain_history(self):
        config, initial = fixture()
        q = initial["questions"][0]
        q["reading_state"] = "uncertain"
        q["observations"][0]["uncertain"] = True
        q["observations"][0]["alternatives"] = ["Undefined key function.", "Possibly intended function, not established."]
        q["uncertainties"] = [{"uncertainty_id": "semantic_u", "kind": "mathematical", "description": "The key function's meaning is undefined.", "region_ids": ["region_2"], "score_relevant": True, "resolved": False, "resolution": None}]
        q["findings"] = [finding("undefined_function", "undefined_function")]
        rev = review(initial)
        resolved = {"target": "uncertainty", "target_id": "semantic_u", "decision": "resolved", "actor_id": "teacher", "authority": "teacher", "reason": "Explicit teacher decision: deduct for an undefined key function."}
        sufficient = {"target": "reading", "target_id": "2", "decision": "sufficient_for_grading", "actor_id": "teacher", "authority": "teacher", "reason": "The written formula is readable; its function remains undefined and the teacher explicitly ruled on that omission."}
        without_reading = records.finalize_record(initial, [rev], adjudication(initial, [resolved]), config)
        self.assertIsNone(without_reading["release"]["score"])
        rulings = adjudication(initial, [resolved, sufficient])
        original = deepcopy(initial)
        final = records.finalize_record(initial, [rev], rulings, config)
        self.assertEqual(final["release"]["state"], "ready")
        self.assertEqual(final["release"]["score"], "9.5")
        self.assertEqual(final["questions"][0]["reading_state"], "uncertain")
        self.assertEqual(final["questions"][0]["observations"], q["observations"])
        self.assertEqual(initial, original)
        self.assertFalse(any(u["uncertainty_id"] == "tool:2:reading" for u in final["questions"][0]["uncertainties"]))
        records.validate_record(final, config, initial=initial, reviews=[rev], rulings=rulings)
        sufficient["actor_id"] = "independent_reader"
        sufficient["authority"] = "independent_reviewer"
        independent = records.finalize_record(initial, [rev], adjudication(initial, [resolved, sufficient]), config)
        self.assertEqual(independent["release"]["state"], "ready")

    def test_reading_sufficiency_cannot_bypass_unresolved_checks_or_missing_pages(self):
        config, initial = fixture()
        q = initial["questions"][0]
        q["reading_state"] = "uncertain"
        q["uncertainties"] = [{"uncertainty_id": "u", "kind": "mathematical", "description": "Synthetic open semantic question.", "region_ids": [], "score_relevant": True, "resolved": False, "resolution": None}]
        sufficient = {"target": "reading", "target_id": "2", "decision": "sufficient_for_grading", "actor_id": "teacher", "authority": "teacher", "reason": "Written formula is readable; semantic judgment is separate."}
        rev = review(initial)
        final = records.finalize_record(initial, [rev], adjudication(initial, [sufficient]), config)
        self.assertIsNone(final["release"]["score"])
        q["uncertainties"] = []
        rev = review(initial)
        rev["question_checks"][0]["decision"] = "needs_human"
        final = records.finalize_record(initial, [rev], adjudication(initial, [sufficient]), config)
        self.assertIsNone(final["release"]["score"])
        # Omit page 2 while retaining valid mappings for all synthetic answers.
        initial["reading"]["regions"] = [dict(r, page_no=1, image_path="synthetic-page-1.png") for r in initial["reading"]["regions"]]
        initial["reading"]["pages_viewed"] = [1]
        initial["reading"]["images_viewed"] = ["synthetic-page-1.png"]
        for question in initial["questions"]:
            question["coverage_checked_pages"] = [1]
        final = records.finalize_record(initial, [review(initial)], adjudication(initial, [sufficient]), config)
        self.assertIsNone(final["release"]["score"])
        self.assertTrue(any(u["uncertainty_id"] == "tool:2:pages" for u in final["questions"][0]["uncertainties"]))

    def test_reading_ruling_cannot_promote_unread_or_unreadable_states(self):
        for state in ("unread", "unreadable"):
            with self.subTest(reading_state=state):
                config, initial = fixture()
                initial["questions"][0]["reading_state"] = state
                sufficient = {"target": "reading", "target_id": "2", "decision": "sufficient_for_grading", "actor_id": "teacher", "authority": "teacher", "reason": "Synthetic proposed reading sufficiency."}
                final = records.finalize_record(initial, [review(initial)], adjudication(initial, [sufficient]), config)
                self.assertIsNone(final["release"]["score"])
        config, initial = fixture()
        needs_human = {"target": "reading", "target_id": "2", "decision": "needs_human", "actor_id": "teacher", "authority": "teacher", "reason": "Explicit further reading review required."}
        final = records.finalize_record(initial, [review(initial)], adjudication(initial, [needs_human]), config)
        self.assertIsNone(final["release"]["score"])

    def test_schema_boolean_is_not_integer_and_extra_fields_rejected(self):
        config, initial = fixture()
        initial["questions"][0]["final_units"] = False
        with self.assertRaises(records.ValidationError):
            records.validate_record(initial, config)
        config, initial = fixture()
        initial["not_in_schema"] = "unexpected"
        with self.assertRaisesRegex(records.ValidationError, "unexpected field"):
            records.validate_record(initial, config)

    def test_final_validation_rejects_forged_score(self):
        config, initial = fixture()
        rev = review(initial)
        final = records.finalize_record(initial, [rev], None, config)
        final["release"]["score"] = "9"
        with self.assertRaisesRegex(records.ValidationError, "recomputation"):
            records.validate_record(final, config, initial=initial, reviews=[rev])


if __name__ == "__main__":
    unittest.main(verbosity=2)
