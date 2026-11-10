"""Pure JSON validation and deterministic, reviewed deduction-unit scoring.

Public entry points: load_config, validate_schema, validate_record,
validate_review, finalize_record, score_total, canonical_sha256.
Nothing in this module writes records, reads student PDFs, or approves output QA.
Pass JSON paths to bind reviews to the exact initial/config file bytes. A dict
instead uses UTF-8 JSON with ensure_ascii=False, sort_keys=True, separators=(',',
':'), allow_nan=False as its explicitly defined canonical hash representation.

Optional rulings are a mapping with the same assignment_id/run_id/submission_id,
initial_record_sha256/source_sha256/config_sha256/rubric_sha256 as a review, plus
"decisions": [{"target": "finding"|"question"|"uncertainty"|"reading", "target_id": str,
"decision": str, "actor_id": str, "authority": "teacher"|"independent_reviewer",
"reason": str}]. Decision values are the review values for findings/questions,
and "resolved"/"needs_human" for uncertainties. Reading targets use a question
ID and "sufficient_for_grading"/"needs_human". Explicit reading sufficiency can
accept an uncertain historical reading only after the question check passed
and every score-relevant uncertainty was resolved; unread/unreadable states
remain blocked. The original reading_state and observation alternatives stay
unchanged. Only an explicitly supplied
teacher ruling overrides conflicting reviews. A finding confirmer must differ
from its proposer. Rulings never infer a teacher decision or change unit values.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal
import hashlib
import json
import math
from pathlib import Path
import re
from typing import Any, Mapping


SCHEMA_DIR = Path(__file__).resolve().parents[1] / "判卷指南" / "通用" / "schemas"


class ValidationError(ValueError):
    """A structural error, invalid binding, or impossible record relationship."""


def canonical_sha256(value: Any) -> str:
    data = json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def _read(value):
    if isinstance(value, (str, Path)):
        path = Path(value)
        raw = path.read_bytes()
        return json.loads(raw.decode("utf-8-sig")), hashlib.sha256(raw).hexdigest(), str(path)
    if not isinstance(value, Mapping):
        raise ValidationError("expected a JSON object or JSON file path")
    data = deepcopy(dict(value))
    return data, canonical_sha256(data), None


def _equal(a, b):
    # JSON numbers compare numerically, but true is never the integer 1.
    if isinstance(a, bool) != isinstance(b, bool):
        return False
    return a == b


def validate_schema(value, schema, *, root=None, path="$"):
    """Validate the exact JSON Schema subset used by the repository schemas.

    Unsupported assertion keywords fail closed. Local $defs references, anyOf,
    enum, objects, arrays, scalar types and their used constraints are supported.
    """
    if isinstance(schema, (str, Path)):
        schema = json.loads(Path(schema).read_text(encoding="utf-8-sig"))
    root = schema if root is None else root
    if isinstance(schema, bool):
        if not schema:
            raise ValidationError(f"{path}: forbidden by schema")
        return
    supported = {"$schema", "$id", "$defs", "title", "description", "$comment",
                 "$ref", "type", "enum", "anyOf", "properties", "required",
                 "additionalProperties", "minProperties", "items", "minItems",
                 "maxItems", "uniqueItems", "minLength", "maxLength", "pattern",
                 "minimum", "maximum"}
    unknown = set(schema) - supported
    if unknown:
        raise ValidationError(f"{path}: unsupported schema keywords {sorted(unknown)}")
    if "$ref" in schema:
        ref = schema["$ref"]
        if not ref.startswith("#/"):
            raise ValidationError(f"{path}: only local schema references supported")
        node = root
        for key in ref[2:].split("/"):
            node = node[key.replace("~1", "/").replace("~0", "~")]
        validate_schema(value, node, root=root, path=path)
    if "anyOf" in schema:
        for candidate in schema["anyOf"]:
            try:
                validate_schema(value, candidate, root=root, path=path)
                break
            except ValidationError:
                pass
        else:
            raise ValidationError(f"{path}: no anyOf branch matches")
    types = {"object": lambda x: isinstance(x, dict),
             "array": lambda x: isinstance(x, list),
             "string": lambda x: isinstance(x, str),
             "integer": lambda x: type(x) is int,
             "number": lambda x: type(x) in (int, float) and math.isfinite(x),
             "boolean": lambda x: type(x) is bool,
             "null": lambda x: x is None}
    if "type" in schema:
        requested = schema["type"]
        requested = requested if isinstance(requested, list) else [requested]
        if any(t not in types for t in requested):
            raise ValidationError(f"{path}: unsupported schema type")
        if not any(types[t](value) for t in requested):
            raise ValidationError(f"{path}: expected {requested}")
    if "enum" in schema and not any(_equal(value, x) for x in schema["enum"]):
        raise ValidationError(f"{path}: value outside enum")
    if isinstance(value, dict):
        missing = set(schema.get("required", [])) - set(value)
        if missing:
            raise ValidationError(f"{path}: missing fields {sorted(missing)}")
        if len(value) < schema.get("minProperties", 0):
            raise ValidationError(f"{path}: too few properties")
        properties = schema.get("properties", {})
        extra = schema.get("additionalProperties", True)
        for key, item in value.items():
            if key in properties:
                validate_schema(item, properties[key], root=root, path=f"{path}.{key}")
            elif extra is False:
                raise ValidationError(f"{path}: unexpected field {key}")
            elif isinstance(extra, dict):
                validate_schema(item, extra, root=root, path=f"{path}.{key}")
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0) or len(value) > schema.get("maxItems", math.inf):
            raise ValidationError(f"{path}: array length out of range")
        if schema.get("uniqueItems"):
            for index, item in enumerate(value):
                if any(_equal(item, earlier) for earlier in value[:index]):
                    raise ValidationError(f"{path}: duplicate array item")
        if "items" in schema:
            for index, item in enumerate(value):
                validate_schema(item, schema["items"], root=root, path=f"{path}[{index}]")
    if isinstance(value, str):
        if not schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", math.inf):
            raise ValidationError(f"{path}: string length out of range")
        if "pattern" in schema and re.search(schema["pattern"], value) is None:
            raise ValidationError(f"{path}: string does not match pattern")
    if type(value) in (int, float):
        if not math.isfinite(value) or not schema.get("minimum", -math.inf) <= value <= schema.get("maximum", math.inf):
            raise ValidationError(f"{path}: number out of range")


def _schema(value, name):
    validate_schema(value, SCHEMA_DIR / f"{name}.schema.json")


@dataclass(frozen=True)
class ConfigContext:
    assignment: dict
    config_sha256: str
    phase: str = "calibration"
    agent_id: str = "main-controller"
    scope: dict | None = None


def load_config(config, *, scope=None, phase="calibration", agent_id="main-controller"):
    """Load assignment JSON and preserve its exact hash; accept dicts for tests.

    Scope is optional for pure-data callers. Supplying it checks the explicit
    selection and allow_grading flag; phase is then read from that scope.
    """
    if isinstance(config, ConfigContext):
        if scope is None:
            return config
        scope, _, _ = _read(scope)
        _schema(scope, "run_scope")
        if scope["assignment_id"] != config.assignment["assignment_id"]:
            raise ValidationError("scope assignment mismatch")
        return ConfigContext(config.assignment, config.config_sha256, scope["phase"], config.agent_id, scope)
    assignment, sha, _ = _read(config)
    _schema(assignment, "assignment")
    qids = assignment["question_ids"]
    scoring = assignment["scoring"]
    if set(qids) != set(scoring["question_rules"]):
        raise ValidationError("question_ids/question_rules coverage mismatch")
    if scoring["model"] != "deduction_units":
        raise ValidationError("unsupported scoring model")
    if Decimal(scoring["floor_score"]) > Decimal(scoring["initial_score"]):
        raise ValidationError("floor_score exceeds initial_score")
    if Decimal(scoring["unit_value"]) <= 0:
        raise ValidationError("unit_value must be positive")
    fraction = Decimal(assignment["review_policy"]["no_deduction_sample_fraction"])
    if not 0 <= fraction <= 1:
        raise ValidationError("invalid no-deduction review fraction")
    if scope is not None:
        scope, _, _ = _read(scope)
        _schema(scope, "run_scope")
        if scope["assignment_id"] != assignment["assignment_id"]:
            raise ValidationError("scope assignment mismatch")
        phase = scope["phase"]
    if phase not in {"documentation", "implementation", "calibration", "production"}:
        raise ValidationError("invalid phase")
    return ConfigContext(assignment, sha, phase, agent_id, scope)


def score_total(config, final_units_by_question):
    """Compute a Decimal from final question units, never from finding totals."""
    ctx = load_config(config)
    assignment = ctx.assignment
    if set(final_units_by_question) != set(assignment["question_ids"]):
        raise ValidationError("question coverage mismatch")
    scoring = assignment["scoring"]
    for qid, units in final_units_by_question.items():
        if type(units) is not int or not 0 <= units <= scoring["question_rules"][qid]["max_units"]:
            raise ValidationError(f"{qid}: invalid final units")
    raw = Decimal(scoring["initial_score"]) - Decimal(scoring["unit_value"]) * sum(final_units_by_question.values())
    return max(Decimal(scoring["floor_score"]), raw)


def _unique(items, field, label):
    if any(not isinstance(item, dict) or field not in item for item in items):
        raise ValidationError(f"missing {label}")
    ids = [item[field] for item in items]
    if len(ids) != len(set(ids)):
        raise ValidationError(f"duplicate {label}")
    return {item[field]: item for item in items}


def _base_record(record, ctx):
    _schema(record, "student_record")
    assignment = ctx.assignment
    if record["assignment_id"] != assignment["assignment_id"]:
        raise ValidationError("record assignment mismatch")
    if record["config_sha256"] != ctx.config_sha256:
        raise ValidationError("record config hash mismatch (rule version changed)")
    if record["rubric_sha256"] != assignment["rubric"]["sha256"]:
        raise ValidationError("record rubric hash mismatch (rule version changed)")
    questions = _unique(record["questions"], "question_id", "question_id")
    if set(questions) != set(assignment["question_ids"]):
        raise ValidationError("record question coverage mismatch")
    reading = record["reading"]
    pages = set(range(1, reading["page_count"] + 1))
    if not set(reading["pages_viewed"]) <= pages:
        raise ValidationError("viewed page out of range")
    regions = _unique(reading["regions"], "region_id", "region_id")
    for region in regions.values():
        x0, y0, x1, y1 = region["bbox_norm"]
        if not x0 < x1 or not y0 < y1 or region["page_no"] not in pages:
            raise ValidationError("invalid region coordinates/page")
        if not set(region["replaces"]) <= set(regions) or region["region_id"] in region["replaces"]:
            raise ValidationError("invalid replaced-region reference")
        if region["page_no"] not in reading["pages_viewed"] or region["image_path"] not in reading["images_viewed"]:
            raise ValidationError("region lacks a viewed page/image record")
    all_findings, uncertainty_ids = [], set()
    for qid, question in questions.items():
        qregions = set(question["region_ids"])
        if not qregions <= set(regions):
            raise ValidationError(f"{qid}: unknown question region")
        if not set(question["coverage_checked_pages"]) <= set(reading["pages_viewed"]):
            raise ValidationError(f"{qid}: coverage contains an unviewed page")
        if question["answer_state"] == "missing_confirmed" and set(question["coverage_checked_pages"]) != pages:
            raise ValidationError(f"{qid}: missing question requires all-page coverage")
        for observation in question["observations"]:
            if observation["region_id"] not in qregions:
                raise ValidationError(f"{qid}: observation outside question regions")
        for uncertainty in question["uncertainties"]:
            if uncertainty["uncertainty_id"] in uncertainty_ids:
                raise ValidationError("duplicate uncertainty_id")
            uncertainty_ids.add(uncertainty["uncertainty_id"])
            if not set(uncertainty["region_ids"]) <= qregions:
                raise ValidationError(f"{qid}: uncertainty outside question regions")
            if uncertainty["resolved"] and not uncertainty["resolution"]:
                raise ValidationError("resolved uncertainty requires a resolution")
        for finding in question["findings"]:
            if not set(finding["region_ids"]) <= qregions:
                raise ValidationError(f"{qid}: finding outside question regions")
        all_findings.extend(question["findings"])
        if record["stage"] == "initial":
            if question["final_units"] is not None:
                raise ValidationError("initial question has final_units")
            if any(f["applied_units"] is not None or f["applied_reason"] is not None for f in question["findings"]):
                raise ValidationError("initial finding has applied units/reason")
    _unique(all_findings, "finding_id", "finding_id")
    if record["stage"] == "initial":
        if record["release"]["score"] is not None or record["release"]["deduction_units"] is not None:
            raise ValidationError("initial record already contains a score")
        if record["release"]["state"] not in {"pending", "needs_human"}:
            raise ValidationError("initial record cannot be ready/final")
    if ctx.scope:
        scope = ctx.scope
        if not scope["allow_grading"] or scope["selection"]["kind"] == "none":
            raise ValidationError("run scope does not authorize grading")
        if scope["selection"]["kind"] == "allowlist":
            norm = lambda p: str(p).replace("\\", "/").casefold()
            if norm(record["source"]["path"]) not in {norm(p) for p in scope["selection"]["files"]}:
                raise ValidationError("source path outside run allowlist")
    return questions, regions


def _review(review, initial, initial_sha, ctx, registry):
    _schema(review, "review")
    expected = {"assignment_id": initial["assignment_id"], "run_id": initial["run_id"],
                "submission_id": initial["submission_id"], "initial_record_sha256": initial_sha,
                "source_sha256": initial["source"]["sha256"],
                "config_sha256": ctx.config_sha256, "rubric_sha256": initial["rubric_sha256"]}
    for key, value in expected.items():
        if review[key] != value:
            raise ValidationError(f"review {key} binding mismatch")
    actor = review["reviewer_agent_id"]
    if actor == initial["agent_id"]:
        raise ValidationError("initial author cannot independently review their own record")
    qids = set(ctx.assignment["question_ids"])
    checked = _unique(review["question_checks"], "question_id", "review question check")
    if set(checked) != set(review["questions_reviewed"]) or not set(checked) <= qids:
        raise ValidationError("review questions/checks coverage mismatch")
    _unique(review["finding_decisions"], "finding_id", "review finding decision")
    for decision in review["finding_decisions"]:
        fid = decision["finding_id"]
        if fid not in registry:
            raise ValidationError(f"review references unknown finding {fid}")
        item = registry[fid]
        if item["owner"] == actor:
            raise ValidationError(f"{fid}: proposer cannot independently confirm own finding")
        if item["qid"] not in checked:
            raise ValidationError(f"{fid}: decision outside reviewed questions")
        question = next(q for q in initial["questions"] if q["question_id"] == item["qid"])
        if not set(decision["evidence_region_ids"]) <= set(question["region_ids"]):
            raise ValidationError(f"{fid}: review evidence outside the finding question")


def _registry(initial, review_data):
    registry = {}
    qmap = {q["question_id"]: q for q in initial["questions"]}
    for qid, question in qmap.items():
        for finding in question["findings"]:
            registry[finding["finding_id"]] = {"qid": qid, "finding": finding, "owner": initial["agent_id"]}
    for review, _, _ in review_data:
        _schema(review, "review")
        for finding in review["additional_findings"]:
            fid, qid = finding["finding_id"], finding["question_id"]
            if fid in registry:
                raise ValidationError(f"duplicate finding_id: {fid}")
            if qid not in qmap or qid not in review["questions_reviewed"]:
                raise ValidationError(f"{fid}: additional finding outside reviewed question")
            if not set(finding["region_ids"]) <= set(qmap[qid]["region_ids"]):
                raise ValidationError(f"{fid}: additional finding outside question regions")
            if finding["applied_units"] is not None or finding["applied_reason"] is not None:
                raise ValidationError("additional finding cannot preassign applied units")
            data = {k: v for k, v in finding.items() if k != "question_id"}
            registry[fid] = {"qid": qid, "finding": data, "owner": review["reviewer_agent_id"]}
    return registry


def validate_review(review, initial, config, *, other_reviews=()):
    """Check a review, including exact byte hash and independent author binding."""
    ctx = load_config(config)
    initial_data, initial_sha, _ = _read(initial)
    if initial_data.get("stage") != "initial":
        raise ValidationError("review requires an initial-stage record")
    _base_record(initial_data, ctx)
    data = _read(review)
    others = [_read(r) for r in other_reviews]
    registry = _registry(initial_data, [data] + others)
    _review(data[0], initial_data, initial_sha, ctx, registry)
    return data[0]


def _rulings(value, initial, initial_sha, ctx, registry):
    if value is None:
        return {}, None
    data, _, ref = _read(value)
    expected = {"assignment_id": initial["assignment_id"], "run_id": initial["run_id"],
                "submission_id": initial["submission_id"], "initial_record_sha256": initial_sha,
                "source_sha256": initial["source"]["sha256"], "config_sha256": ctx.config_sha256,
                "rubric_sha256": initial["rubric_sha256"]}
    if set(data) != set(expected) | {"decisions"} or not isinstance(data["decisions"], list):
        raise ValidationError("invalid rulings fields")
    for key, expected_value in expected.items():
        if data[key] != expected_value:
            raise ValidationError(f"rulings {key} binding mismatch")
    qids = set(ctx.assignment["question_ids"])
    uids = {u["uncertainty_id"] for q in initial["questions"] for u in q["uncertainties"]}
    result = {}
    choices = {"finding": {"confirmed", "rejected", "needs_human"},
               "question": {"passed", "needs_human"},
               "uncertainty": {"resolved", "needs_human"},
               "reading": {"sufficient_for_grading", "needs_human"}}
    for index, decision in enumerate(data["decisions"]):
        fields = {"target", "target_id", "decision", "actor_id", "authority", "reason"}
        if not isinstance(decision, dict) or set(decision) != fields:
            raise ValidationError("invalid ruling decision fields")
        if not all(isinstance(v, str) and v.strip() for v in decision.values()):
            raise ValidationError("ruling fields must be nonempty strings")
        target, tid = decision["target"], decision["target_id"]
        if target not in choices or decision["decision"] not in choices[target]:
            raise ValidationError("invalid ruling target/decision")
        if decision["authority"] not in {"teacher", "independent_reviewer"}:
            raise ValidationError("ruling requires explicit authority")
        if (target, tid) in result:
            raise ValidationError("duplicate ruling target")
        valid_ids = {"finding": registry, "question": qids, "uncertainty": uids, "reading": qids}[target]
        if tid not in valid_ids:
            raise ValidationError("ruling references unknown target")
        proposer = registry[tid]["owner"] if target == "finding" else initial["agent_id"]
        if decision["actor_id"] == proposer:
            raise ValidationError("ruling actor cannot confirm their own judgment")
        if decision["authority"] == "independent_reviewer" and decision["actor_id"] == ctx.agent_id:
            raise ValidationError("controller cannot substitute for independent review")
        item = dict(decision)
        item["reference"] = f"{ref or 'rulings'}#decisions/{index}"
        result[(target, tid)] = item
    return result, ref or "rulings"


def _resolve(votes, ruling, default):
    """Return decision and evidence reference; disagreements remain unresolved."""
    if ruling and ruling["authority"] == "teacher":
        return ruling["decision"], ruling["reference"]
    if ruling:
        votes = votes + [(ruling["decision"], ruling["reference"])]
    values = {v[0] for v in votes}
    if not values:
        return default, None
    if len(values) != 1:
        return "needs_human", "; ".join(v[1] for v in votes)
    return votes[0][0], "; ".join(dict.fromkeys(v[1] for v in votes))


def _block(question, code, description):
    uid = f"tool:{question['question_id']}:{code}"
    if not any(u["uncertainty_id"] == uid for u in question["uncertainties"]):
        question["uncertainties"].append({"uncertainty_id": uid, "kind": "policy",
            "description": description, "region_ids": [], "score_relevant": True,
            "resolved": False, "resolution": None})


def finalize_record(initial, reviews, rulings, config, *, events=(), adjustments=()):
    """Return a new final-stage record, ready or needs_human; never write files.

    Missing independent confirmation, conflicting reviews, partial calibration
    review, or score-relevant uncertainty keep the score and total units null.
    The controller must separately perform source/visual/output QA before final
    publication. Existing claimed review_state values never substitute for the
    supplied, hash-bound independent evidence.
    """
    ctx = load_config(config)
    if ctx.phase not in {"calibration", "production"}:
        raise ValidationError("this phase does not authorize student scores")
    data, initial_sha, _ = _read(initial)
    if data.get("stage") != "initial":
        raise ValidationError("finalize_record requires an initial-stage record")
    _, regions = _base_record(data, ctx)
    reviews = list(reviews)
    review_data = [_read(r) for r in reviews]
    _unique([r[0] for r in review_data], "review_id", "review_id")
    import lifecycle
    controls = lifecycle.decisions(initial, reviews, ctx, events, adjustments)
    review_data = [r for r in review_data if r[0]['review_id'] not in controls['invalid_reviews']]
    registry = _registry(data, review_data)
    for review, _, _ in review_data:
        _review(review, data, initial_sha, ctx, registry)
    adjudications, ruling_ref = _rulings(rulings, data, initial_sha, ctx, registry)
    result = deepcopy(data)
    result["stage"], result["agent_id"] = "final", ctx.agent_id
    if controls['identity'] is not None:
        result['identity'] = controls['identity']
    qmap = {q["question_id"]: q for q in result["questions"]}
    for question in qmap.values():
        question["findings"] = []
    fvotes, qvotes = {}, {}
    review_refs = []
    for review, _, path in review_data:
        ref = path or review["review_id"]
        review_refs.append(ref)
        for decision in review["finding_decisions"]:
            fvotes.setdefault(decision["finding_id"], []).append((decision["decision"], ref))
        for check in review["question_checks"]:
            wait_ref = controls['waiting'].get((review['review_id'], check['question_id']))
            decision = 'passed' if wait_ref is not None else check['decision']
            qvotes.setdefault(check["question_id"], []).append((decision, wait_ref or ref))
    if ruling_ref:
        review_refs.append(ruling_ref)
    review_refs.extend(controls['references'])
    for fid in sorted(registry):
        item = registry[fid]
        finding = deepcopy(item["finding"])
        required = finding["proposed_units"] > 0 or finding["kind"] == "missing_question"
        state, ref = _resolve(fvotes.get(fid, []), adjudications.get(("finding", fid)),
                              "unreviewed" if required else "not_required")
        finding["review_state"], finding["review_record_path"] = state, ref
        finding["applied_units"], finding["applied_reason"] = None, "pending independent confirmation"
        if state == "rejected":
            finding["applied_units"], finding["applied_reason"] = 0, "rejected by independent review"
        elif state == "not_required":
            finding["applied_units"], finding["applied_reason"] = 0, "zero-unit note; no deduction"
        qmap[item["qid"]]["findings"].append(finding)
    qids = set(ctx.assignment["question_ids"])
    full_review = any(set(r[0]["questions_reviewed"]) == qids for r in review_data)
    needs_full = ctx.phase == "calibration" and ctx.assignment["review_policy"]["calibration_independent_full_review"]
    page_set = set(range(1, data["reading"]["page_count"] + 1))
    global_reasons = []
    if result["identity"]["status"] != "confirmed" or not result["identity"]["student_id"] or not result["identity"]["name"]:
        global_reasons.append(("identity", "Student identity remains unconfirmed."))
    if set(data["reading"]["pages_viewed"]) != page_set or not data["reading"]["images_viewed"]:
        global_reasons.append(("pages", "All source pages must have actual image-view records."))
    if needs_full and not full_review:
        global_reasons.append(("calibration_review", "Calibration requires a complete independent review of every configured question."))
    for qid in ctx.assignment["question_ids"]:
        question = qmap[qid]
        state, _ = _resolve(qvotes.get(qid, []), adjudications.get(("question", qid)), "pending")
        question["question_review_state"] = state
        for uncertainty in question["uncertainties"]:
            ruling = adjudications.get(("uncertainty", uncertainty["uncertainty_id"]))
            if ruling:
                uncertainty["resolved"] = ruling["decision"] == "resolved"
                uncertainty["resolution"] = ruling["reason"] if uncertainty["resolved"] else None
            supplemental = controls['uncertainties'].get((qid, uncertainty['uncertainty_id']))
            if supplemental is not None:
                if ruling and ruling['authority'] == 'teacher' and ruling['decision'] == 'needs_human':
                    if supplemental[2] != 'teacher' or supplemental[3] != ruling['reference']:
                        raise ValidationError('explicit teacher uncertainty ruling requires an explicit teacher replacement')
                uncertainty['resolved'], uncertainty['resolution'] = True, supplemental[0]
        for code, description in global_reasons:
            _block(question, code, description)
        if state != "passed":
            # Production unselected clean questions may be outside the sample.
            clean = (not any(f["proposed_units"] > 0 or f["kind"] == "missing_question" for f in question["findings"])
                     and question["answer_state"] == "present")
            if ctx.phase == "production" and clean and state == "pending":
                question["question_review_state"] = "not_selected"
            else:
                _block(question, "question_review", "The independent question check is missing or unresolved.")
        reading_ruling = adjudications.get(("reading", qid))
        reading_blocked = question["reading_state"] != "clear"
        if reading_ruling:
            if reading_ruling["decision"] == "needs_human":
                reading_blocked = True
            elif (question["reading_state"] == "uncertain" and state == "passed"
                  and all(not u["score_relevant"] or u["resolved"] for u in question["uncertainties"])):
                # Sufficient evidence to grade is distinct from recovering a
                # symbol's intended meaning. Preserve the initial reading and
                # alternatives; the bound ruling supplies the audit trail.
                reading_blocked = False
        if qid in controls['reading'] and state == 'passed' and all(
                not u['score_relevant'] or u['resolved'] for u in question['uncertainties']):
            supplemental = controls['reading'][qid]
            if reading_ruling and reading_ruling['authority'] == 'teacher' and reading_ruling['decision'] == 'needs_human':
                if supplemental[1] != 'teacher' or supplemental[2] != reading_ruling['reference']:
                    raise ValidationError('explicit teacher reading ruling requires an explicit teacher replacement')
            reading_blocked = False
        if reading_blocked:
            _block(question, "reading", "The question reading remains uncertain or incomplete.")
        if question["answer_state"] == "missing_candidate":
            missing = [f for f in question["findings"] if f["kind"] == "missing_question"]
            if missing and all(f["review_state"] == "confirmed" for f in missing) and state == "passed" and set(question["coverage_checked_pages"]) == page_set:
                question["answer_state"] = "missing_confirmed"
            else:
                _block(question, "missing", "Missing-question candidate needs full-page coverage and independent confirmation.")
        if question["answer_state"] == "present" and not any(regions[r]["role"] == "solution" and regions[r]["validity"] == "active" for r in question["region_ids"]):
            _block(question, "solution", "No active solution region is mapped to this present answer.")
        if question["answer_state"] == "missing_confirmed" and any(
                f["kind"] == "missing_question" and f["review_state"] != "confirmed"
                for f in question["findings"]):
            _block(question, "missing_conflict", "The missing-answer state conflicts with an unresolved or rejected missing finding.")
        for finding in question["findings"]:
            relevant = finding["proposed_units"] > 0 or finding["kind"] == "missing_question"
            if relevant and finding["review_state"] not in {"confirmed", "rejected"}:
                _block(question, f"finding:{finding['finding_id']}", f"Finding {finding['finding_id']} lacks a closed independent decision.")
            if finding["review_state"] == "confirmed" and relevant:
                if finding["kind"] == "missing_question":
                    if question["answer_state"] != "missing_confirmed":
                        _block(question, "missing_state", "Confirmed missing-question finding conflicts with the answer state.")
                elif not finding["region_ids"] or any(regions[r]["validity"] != "active" or regions[r]["role"] != "solution" for r in finding["region_ids"]):
                    _block(question, f"evidence:{finding['finding_id']}", "Confirmed deduction requires active solution evidence; deleted/uncertain regions cannot support it.")
        blocked = any(u["score_relevant"] and not u["resolved"] for u in question["uncertainties"])
        if blocked:
            question["final_units"] = None
            question["question_review_state"] = "needs_human"
            continue
        rules = ctx.assignment["scoring"]["question_rules"][qid]
        confirmed = [f for f in question["findings"] if f["review_state"] == "confirmed"]
        candidates = {f['finding_id']: f['proposed_units'] for f in confirmed}
        root_adjustments, finding_adjustments, question_adjustment = {}, {}, None
        for payload, reference, reason in controls['adjustments']:
            scope = payload['scope']
            if scope['question_id'] != qid:
                continue
            info = (payload['units'], reference, reason)
            if scope['kind'] == 'finding':
                finding_adjustments[scope['target_id']] = info
                if scope['target_id'] in candidates:
                    candidates[scope['target_id']] = payload['units']
            elif scope['kind'] == 'root':
                root_adjustments[scope['target_id']] = info
            else:
                question_adjustment = info
        def adjusted_reason(info, original):
            return 'bound score adjustment: ' + info[1] + '; ' + info[2] + '; ' + original
        if question["answer_state"] == "missing_confirmed":
            units = min(rules["missing_units"], rules["max_units"])
            missing = [f for f in confirmed if f["kind"] == "missing_question"]
            missing_adjustment = None
            if missing:
                missing_adjustment = root_adjustments.get(missing[0]['root_cause_id']) or finding_adjustments.get(missing[0]['finding_id'])
            if missing_adjustment is not None:
                units = min(missing_adjustment[0], rules['max_units'])
            for finding in confirmed:
                finding["applied_units"] = units if missing and finding is missing[0] else 0
                finding["applied_reason"] = "configured missing-question units" if finding["applied_units"] else "whole-question missing takes precedence"
                if missing_adjustment is not None and finding is missing[0]:
                    finding['applied_reason'] = adjusted_reason(missing_adjustment, finding['applied_reason'])
        else:
            winners = {}
            if ctx.assignment["scoring"]["cascade_policy"] == "root_once_per_question":
                for finding in confirmed:
                    root = finding["root_cause_id"]
                    if root not in winners or candidates[finding['finding_id']] > candidates[winners[root]['finding_id']]:
                        winners[root] = finding
            # An explicit root-scoped teacher adjustment sets that whole
            # group's charge even under an otherwise per-occurrence policy.
            for root in root_adjustments:
                group = [f for f in confirmed if f['root_cause_id'] == root]
                if group:
                    winners[root] = max(group, key=lambda f: candidates[f['finding_id']])
            units = 0
            for finding in confirmed:
                if finding['root_cause_id'] in winners and winners[finding["root_cause_id"]] is not finding:
                    finding["applied_units"], finding["applied_reason"] = 0, "same root cause; maximum counted once"
                    nonwinner_adjustment = root_adjustments.get(finding['root_cause_id']) or finding_adjustments.get(finding['finding_id'])
                    if nonwinner_adjustment is not None:
                        finding['applied_reason'] = adjusted_reason(nonwinner_adjustment, finding['applied_reason'])
                    continue
                root_adjustment = root_adjustments.get(finding['root_cause_id'])
                effective = root_adjustment[0] if root_adjustment is not None else candidates[finding['finding_id']]
                amount = min(effective, rules["max_units"] - units)
                finding["applied_units"] = amount
                finding["applied_reason"] = "confirmed deduction" if amount == effective else "question cap reached or truncated"
                applied_adjustment = root_adjustment or finding_adjustments.get(finding['finding_id'])
                if applied_adjustment is not None:
                    finding['applied_reason'] = adjusted_reason(applied_adjustment, finding['applied_reason'])
                units += amount
        if question_adjustment is not None:
            units, _, _ = question_adjustment
            if units and not confirmed:
                raise ValidationError('positive question adjustment requires an independently confirmed finding')
            remaining = units
            for finding in confirmed:
                finding['applied_units'] = min(finding['applied_units'], remaining)
                remaining -= finding['applied_units']
                finding['applied_reason'] = adjusted_reason(question_adjustment, finding['applied_reason'])
            if remaining:
                confirmed[0]['applied_units'] += remaining
        question["final_units"] = units
    final_units = {q["question_id"]: q["final_units"] for q in result["questions"]}
    ready = all(v is not None for v in final_units.values())
    result["release"] = {"state": "ready" if ready else "needs_human",
        "score": format(score_total(ctx, final_units), "f") if ready else None,
        "deduction_units": sum(final_units.values()) if ready else None,
        "review_records": list(dict.fromkeys(review_refs)), "feedback_pdf": None, "annotated_pdf": None}
    _schema(result, "student_record")
    return result


def validate_record(record, config, scope=None, *, initial=None, reviews=None, rulings=None, events=(), adjustments=()):
    """Validate initial semantics, or replay finalization for a final record.

    Final replay requires initial and reviews, so asserted review_state fields
    cannot launder deductions. This does not certify PDF/source/output visual QA.
    """
    ctx = load_config(config, scope=scope)
    data, _, _ = _read(record)
    _base_record(data, ctx)
    if data["stage"] == "final":
        if initial is None or reviews is None:
            raise ValidationError("final validation requires initial and review evidence")
        expected = finalize_record(initial, reviews, rulings, ctx, events=events, adjustments=adjustments)
        if data["questions"] != expected["questions"]:
            raise ValidationError("final questions do not match reviewed recomputation")
        for key in ("assignment_id", "run_id", "submission_id", "source", "config_sha256", "rubric_sha256", "identity", "reading", "agent_id"):
            if data[key] != expected[key]:
                raise ValidationError(f"final {key} differs from bound initial")
        for key in ("score", "deduction_units", "review_records"):
            if data["release"][key] != expected["release"][key]:
                raise ValidationError(f"final release {key} does not match recomputation")
        if expected["release"]["state"] == "needs_human" and data["release"]["state"] != "needs_human":
            raise ValidationError("unresolved record cannot be released")
        if expected["release"]["state"] == "ready" and data["release"]["state"] not in {"ready", "final"}:
            raise ValidationError("invalid final release state")
    return data
