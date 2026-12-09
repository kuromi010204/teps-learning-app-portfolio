"""Option-by-option question analysis written in advance by an AI session, shown as "AI 작성 · 검토 전".

The DOCX source has no explanations and the app makes no live AI call (no API key, no external transfer, no cost).
Instead an AI session analyses the staged questions once and the result is kept as local data OUTSIDE the
repository and the DOCX data root (`TEPS_AI_ANALYSIS`, no default; tests use temporary files). This module only
reads and checks that file; it never writes it, and nothing here changes staging, registry, log or answers.

File, schema `teps-ai-analysis/1`:
    {"schema", "source_id", "generator": {"kind": "ai", "by", "model", "created_at"},
     "items": {question_id: item}}
    item = {"question_fingerprint", "answer_option_id", "answer_basis": "docx_marker"|"verified",
            "status": "analysed"|"needs_review", "review_reasons": [code, …],
            "question_kind": KIND, "task": text,           # what the question asks (AI description)
            "agrees_with_candidate": true|false|null,
            "options": {option_id: {"assessment": "fits"|"does_not_fit"|"unclear", "explanation": text,
                                    "evidence": [quote, …], "traps": [A2 category, …],
                                    "absence": true?}},     # optional: judgment rests on content NOT found
            "observed_features": [FEATURE, …]?,            # optional: what the AI saw in the question itself
            "review": {"state": "unreviewed", …}}
`absence` marks a "not in the passage" judgment: a quote can only show where a claim appears, never that the
passage lacks it, so the page labels such a judgment instead of presenting it as a proven fact. It is accepted only on
options assessed `does_not_fit` or `unclear`. `observed_features` record question forms the AI observed (negative
stem, connector blank, sentence-flow item) that the parser's question type does not carry; they are shown as AI
observations only and never change the plausibility rules, which stay bound to the staged question type.

Deterministic checks on every read (AI_DESIGN.md §4 validation rules 1, 2, 3, 4, 5):
- schema, enums and lengths (rule 1); every quote is an exact substring, after whitespace normalisation, of the
  passage, stem or an option of THIS question (rule 2) and the place where it was found is reported;
- `agrees_with_candidate` false (rule 3) is only accepted on a `needs_review` item with `candidate_disputed`, and
  its option explanations are then not shown as explanations;
- traps are A2 categories plausible for the staged question type and polarity (rule 4), never `time_pressure`
  (rule 5), and only on options assessed `does_not_fit`; they describe a trap the option may set, not a diagnosis
  of the learner;
- the item is bound to the question content fingerprint and to the answer candidate it was written for; a changed
  question or candidate makes it `stale` (not shown).
An item failing a check is `invalid` (not shown, problem code given). The analysis is never an answer
verification: the candidate keeps its own basis and label.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from backend.practice import PROVISIONAL_BASIS, SCORED_STATUS, PracticeError, PracticeSet, check_answer

SCHEMA = "teps-ai-analysis/1"
API = "teps-backend-ai-analysis/1"
LABEL = "AI 작성 · 검토 전"
MAX_TEXT = 500
MAX_QUOTE = 300
MAX_QUOTES = 3
KINDS = {"blank_completion", "main_idea", "detail", "inference", "irrelevant_sentence", "vocabulary", "other"}
ASSESSMENTS = {"fits", "does_not_fit", "unclear"}
FEATURES = {"negative_stem", "connector_blank", "sentence_flow"}
REVIEW_REASONS = {"candidate_disputed", "evidence_insufficient", "question_text_incomplete", "option_ambiguous",
                  "multiple_options_fit", "no_option_fits"}
_ITEM_KEYS = {"question_fingerprint", "answer_option_id", "answer_basis", "status", "review_reasons",
              "question_kind", "task", "agrees_with_candidate", "options", "review", "observed_features"}


class AiAnalysisError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _ws(text: str) -> str:
    return " ".join(text.split())


def _haystacks(q: dict) -> dict[str, str]:
    return {"passage": _ws(q["passage"]["text"]), "stem": _ws(q["stem"]),
            **{f"option:{o['option_id']}": _ws(o["text"]) for o in q["options"]}}


def _text_ok(v, limit=MAX_TEXT) -> bool:
    return isinstance(v, str) and bool(v.strip()) and len(v) <= limit


def _candidate(ps: PracticeSet, qid: str) -> tuple[str | None, str | None]:
    if qid in ps._answers:
        return ps._answers[qid], SCORED_STATUS
    if qid in ps._provisional:
        return ps._provisional[qid], PROVISIONAL_BASIS
    return None, None


def read_file(path, source_id: str) -> dict:
    """{"generator": …, "items": {…}} of a readable file for this source; AiAnalysisError otherwise."""
    p = Path(path)
    if not p.exists():
        raise AiAnalysisError("ai_analysis_missing")
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        raise AiAnalysisError("ai_analysis_unreadable") from None
    if (not isinstance(doc, dict) or doc.get("schema") != SCHEMA or doc.get("source_id") != source_id
            or not isinstance(doc.get("items"), dict) or not isinstance(doc.get("generator"), dict)
            or doc["generator"].get("kind") != "ai"):
        raise AiAnalysisError("ai_analysis_unreadable")
    return doc


def evaluate(ps: PracticeSet, qid: str, item) -> dict:
    """One stored item against the current question: {"state": valid|stale|invalid, "problem", …checked fields}."""
    from backend.error_analysis import plausible_categories
    q = next((v for v in ps.questions if v["question_id"] == qid), None)
    if q is None:
        return {"state": "invalid", "problem": "question_unknown"}
    if not isinstance(item, dict) or set(item) - _ITEM_KEYS or not {"question_fingerprint", "answer_option_id",
                                                                     "status", "options"} <= set(item):
        return {"state": "invalid", "problem": "item_invalid"}
    cand, basis = _candidate(ps, qid)
    if item["question_fingerprint"] != ps._fingerprints.get(qid):
        return {"state": "stale", "problem": "question_changed"}
    if cand is None or item["answer_option_id"] != cand:
        return {"state": "stale", "problem": "answer_candidate_changed"}
    status, reasons = item["status"], item.get("review_reasons") or []
    if status not in ("analysed", "needs_review") or not isinstance(reasons, list) \
            or any(r not in REVIEW_REASONS for r in reasons) or len(set(reasons)) != len(reasons):
        return {"state": "invalid", "problem": "status_invalid"}
    if (status == "needs_review") != bool(reasons):
        return {"state": "invalid", "problem": "status_invalid"}
    if item.get("question_kind") not in KINDS or not _text_ok(item.get("task")):
        return {"state": "invalid", "problem": "task_invalid"}
    feats = item.get("observed_features") or []
    if not isinstance(feats, list) or any(f not in FEATURES for f in feats) or len(set(feats)) != len(feats):
        return {"state": "invalid", "problem": "features_invalid"}
    agrees = item.get("agrees_with_candidate")
    if agrees not in (True, False, None):
        return {"state": "invalid", "problem": "agreement_invalid"}
    disputed = agrees is False
    if disputed != ("candidate_disputed" in reasons):
        return {"state": "invalid", "problem": "agreement_invalid"}
    if status == "analysed" and agrees is not True:
        return {"state": "invalid", "problem": "agreement_invalid"}
    opts = item["options"]
    ids = [o["option_id"] for o in q["options"]]
    if not isinstance(opts, dict) or set(opts) - set(ids):
        return {"state": "invalid", "problem": "option_invalid"}
    if status == "analysed" and set(opts) != set(ids):
        return {"state": "invalid", "problem": "option_missing"}
    cats, _excluded = plausible_categories(q["question_type"], ps._polarity.get(qid))
    hay = _haystacks(q)
    checked = {}
    for oid in ids:
        if oid not in opts:
            continue
        o = opts[oid]
        if not isinstance(o, dict) or set(o) - {"assessment", "explanation", "evidence", "traps", "absence"}:
            return {"state": "invalid", "problem": "option_invalid"}
        absence = o.get("absence", False)
        if absence not in (True, False) or (absence and o.get("assessment") == "fits"):
            return {"state": "invalid", "problem": "absence_invalid"}
        a, ev, traps = o.get("assessment"), o.get("evidence") or [], o.get("traps") or []
        if a not in ASSESSMENTS or not _text_ok(o.get("explanation")):
            return {"state": "invalid", "problem": "option_invalid"}
        if not isinstance(ev, list) or len(ev) > MAX_QUOTES or (a != "unclear" and not ev):
            return {"state": "invalid", "problem": "evidence_required"}
        found = []
        for quote in ev:
            if not _text_ok(quote, MAX_QUOTE):
                return {"state": "invalid", "problem": "quote_invalid"}
            where = [k for k, v in hay.items() if _ws(quote) in v]
            if not where:
                return {"state": "invalid", "problem": "quote_not_in_question"}
            found.append({"quote": quote, "found_in": where[0]})
        if not isinstance(traps, list) or len(set(traps)) != len(traps) or (traps and a != "does_not_fit") \
                or any(t not in cats for t in traps):
            return {"state": "invalid", "problem": "trap_not_plausible"}
        if status == "analysed" and oid == cand and a != "fits":
            return {"state": "invalid", "problem": "agreement_invalid"}
        if status == "analysed" and oid != cand and a == "fits":
            return {"state": "invalid", "problem": "agreement_invalid"}
        checked[oid] = {"assessment": a, "explanation": o["explanation"], "evidence": found, "traps": list(traps),
                        "absence": absence}
    return {"state": "valid", "problem": None, "status": status, "review_reasons": list(reasons),
            "question_kind": item["question_kind"], "task": item["task"], "agrees_with_candidate": agrees,
            "written_for_basis": item.get("answer_basis"), "current_basis": basis, "options": checked,
            "observed_features": list(feats),
            "review_state": (item.get("review") or {}).get("state", "unreviewed")}


def analysis_for(path, ps: PracticeSet, qid: str) -> dict:
    """State of the analysis of one question: not_configured | missing file codes | absent | evaluate()."""
    if not path:
        return {"state": "not_configured", "problem": None}
    try:
        doc = read_file(path, ps.source_id)
    except AiAnalysisError as e:
        return {"state": "unavailable", "problem": e.code}
    if qid not in doc["items"]:
        return {"state": "absent", "problem": None}
    out = evaluate(ps, qid, doc["items"][qid])
    out["generator"] = {k: doc["generator"].get(k) for k in ("kind", "by", "model", "created_at", "revision")}
    return out


def view(ps: PracticeSet, qid: str, a: dict, *, provisional: bool, chosen: str | None) -> dict:
    """The page view of one question's analysis (labelled; disputed explanations are withheld, rule 3)."""
    from backend.error_analysis import TAXONOMY
    q = next(v for v in ps.questions if v["question_id"] == qid)
    out = {"state": a["state"], "problem": a.get("problem"), "label": LABEL, "source": "ai",
           "requires_human_review": qid in ps._human_review}
    if a["state"] != "valid":
        return out
    cand = _candidate(ps, qid)[0]
    disputed = a["agrees_with_candidate"] is False
    out.update({"status": a["status"], "review_reasons": a["review_reasons"], "question_kind": a["question_kind"],
                "task": a["task"], "generator": a.get("generator"), "review_state": a["review_state"],
                "observed_features": a["observed_features"],
                "explanations_withheld": disputed, "provisional": provisional, "options": []})
    for o in q["options"]:
        c = a["options"].get(o["option_id"])
        row = {"option_id": o["option_id"], "label": o["label"], "text": o["text"],
               "is_candidate": o["option_id"] == cand, "is_chosen": o["option_id"] == chosen,
               "analysis": None}
        if c is not None and not disputed:
            row["analysis"] = {"assessment": c["assessment"], "explanation": c["explanation"],
                               "evidence": c["evidence"], "absence": c["absence"],
                               "traps": [{"code": t, "label": TAXONOMY[t]} for t in c["traps"]]}
        out["options"].append(row)
    return out


def explanation(ps: PracticeSet, qid: str, option_id: str, mode: str = "verified", *, path=None) -> dict:
    """Option-by-option analysis after a SCORED check (correct or wrong); refused otherwise so that the candidate is
    never revealed before an answer was checked."""
    result = check_answer(ps, qid, option_id, mode)
    if not result["scored"]:
        raise PracticeError("not_scored")
    provisional = bool(result.get("provisional"))
    a = analysis_for(path, ps, qid)
    return {"api": API, "status": "ok", "question_id": qid, "mode": mode, "correct": result["correct"],
            "answer_basis": PROVISIONAL_BASIS if provisional else SCORED_STATUS,
            "ai": view(ps, qid, a, provisional=provisional, chosen=option_id)}


def summary(path, ps: PracticeSet) -> dict:
    """Counts only (no text): how many questions have a shown analysis, need review, are stale/invalid/absent."""
    doc = read_file(path, ps.source_id)
    counts = {"questions": len(ps.questions), "analysed": 0, "needs_review": 0, "absent": 0, "stale": 0,
              "invalid": 0, "options_shown": 0, "absence_options": 0}
    features = {}
    problems, reasons = {}, {}
    for q in ps.questions:
        qid = q["question_id"]
        if qid not in doc["items"]:
            counts["absent"] += 1
            continue
        a = evaluate(ps, qid, doc["items"][qid])
        if a["state"] != "valid":
            counts[a["state"]] += 1
            problems[a["problem"]] = problems.get(a["problem"], 0) + 1
            continue
        counts[a["status"]] += 1
        counts["options_shown"] += len(a["options"])
        counts["absence_options"] += sum(1 for o in a["options"].values() if o["absence"])
        for f in a["observed_features"]:
            features[f] = features.get(f, 0) + 1
        for r in a["review_reasons"]:
            reasons[r] = reasons.get(r, 0) + 1
    extra = sorted(set(doc["items"]) - {q["question_id"] for q in ps.questions})
    return {"counts": counts, "problems": problems, "review_reasons": reasons, "observed_features": features,
            "unknown_items": len(extra), "revision": doc["generator"].get("revision")}


def _main(argv: list[str]) -> int:
    """`python -m backend.ai_analysis <docx root> <source_id> <analysis file>`: counts only, read-only."""
    if len(argv) != 3:
        print("usage: python -m backend.ai_analysis <docx root> <source_id> <analysis file>", file=sys.stderr)
        return 2
    from backend.practice import load_practice_set
    root, sid, path = argv
    try:
        ps = load_practice_set(root, sid)
        print(json.dumps(summary(path, ps), sort_keys=True))
    except (PracticeError, AiAnalysisError) as e:
        print(json.dumps({"error": e.code}))
        return 1
    return 0


if __name__ == "__main__":
    os.environ.pop("TEPS_DATA_DIR", None)
    sys.exit(_main(sys.argv[1:]))
