"""Evidence notes for wrong-answer analysis: written by the USER, validated by code (AI_DESIGN.md §4 rules), shown with
their source and state. No external API, no generated text.

Why notes: the DOCX source has no explanations (DOCX_INGESTION_ARCHITECTURE.md §3.2, §10: none may be presented as
source content), and the designed A2 AI analysis needs an approved API setup that does not exist. A note is the
user's own reasoning for one question, never shown as source content or as an AI or verified explanation.

One local JSON file (`TEPS_ANALYSIS_NOTES`, no default; tests use temporary files), schema `teps-analysis-notes/1`:
    {"schema", "source_id", "notes": {question_id: note}}
    note = {"question_fingerprint", "answer_option_id", "answer_basis": "verified"|"docx_marker", "author",
            "updated_at", "key": part | null, "distractors": {option_id: part + {"category"}}}
    part = {"reason": text (1..600 chars), "evidence": [quote (1..300 chars), …] (1..3)}

Deterministic checks (AI_DESIGN.md §4, validation rules 1, 2, 4), on every save AND every read:
- every evidence quote is an exact substring, after whitespace normalisation, of the question's passage, stem or
  options (rule 2: invented quotes are rejected);
- a distractor category is in the fixed A2 enum and plausible for the question type (rule 4, via
  `backend.error_analysis.plausible_categories`); `time_pressure` is never accepted from a note (rule 5);
- the note is bound to the question content (`item_content_fingerprint`) and to the answer candidate it was written
  for; a changed question or candidate makes the note `stale` and it is not shown.
Writes: one question per save, atomic replace, only to the configured file; never to staging, registry or log.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

from backend.practice import PROVISIONAL_BASIS, SCORED_STATUS, PracticeError, PracticeSet

SCHEMA = "teps-analysis-notes/1"
MAX_REASON = 600
MAX_QUOTE = 300
MAX_QUOTES = 3
_USER = re.compile(r"^user:[A-Za-z0-9_.-]+$")


class NotesError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _ws(text: str) -> str:
    return " ".join(text.split())


def _haystacks(q: dict) -> dict[str, str]:
    return {"passage": _ws(q["passage"]["text"]), "stem": _ws(q["stem"]),
            **{f"option:{o['option_id']}": _ws(o["text"]) for o in q["options"]}}


def _check_part(part, q: dict, *, distractor: bool, polarity: str | None = None) -> tuple[str | None, list[dict]]:
    """(problem code or None, evidence with where each quote was found)."""
    from backend.error_analysis import plausible_categories
    if not isinstance(part, dict):
        return "part_invalid", []
    allowed = {"reason", "evidence"} | ({"category"} if distractor else set())
    if set(part) - allowed or not {"reason", "evidence"} <= set(part):
        return "part_invalid", []
    reason, evidence = part["reason"], part["evidence"]
    if not isinstance(reason, str) or not reason.strip() or len(reason) > MAX_REASON:
        return "reason_invalid", []
    if not isinstance(evidence, list) or not 1 <= len(evidence) <= MAX_QUOTES:
        return "evidence_required", []
    hay = _haystacks(q)
    found = []
    for quote in evidence:
        if not isinstance(quote, str) or not quote.strip() or len(quote) > MAX_QUOTE:
            return "quote_invalid", []
        where = [k for k, v in hay.items() if _ws(quote) in v]
        if not where:
            return "quote_not_in_question", []
        found.append({"quote": quote, "found_in": where[0]})
    if distractor:
        cats, _excluded = plausible_categories(q["question_type"], polarity)
        if part.get("category") not in cats:
            return "category_not_plausible", []
    return None, found


def _candidate(ps: PracticeSet, qid: str) -> tuple[str | None, str | None]:
    if qid in ps._answers:
        return ps._answers[qid], SCORED_STATUS
    if qid in ps._provisional:
        return ps._provisional[qid], PROVISIONAL_BASIS
    return None, None


def evaluate(ps: PracticeSet, qid: str, note) -> dict:
    """State of one stored note against the current question: valid | stale | invalid (+ checked parts)."""
    q = next((v for v in ps.questions if v["question_id"] == qid), None)
    if q is None or not isinstance(note, dict):
        return {"state": "invalid", "problem": "question_unknown"}
    cand, basis = _candidate(ps, qid)
    if note.get("question_fingerprint") != ps._fingerprints.get(qid):
        return {"state": "stale", "problem": "question_changed"}
    if cand is None or note.get("answer_option_id") != cand:
        return {"state": "stale", "problem": "answer_candidate_changed"}
    if not isinstance(note.get("author"), str) or not _USER.match(note["author"]):
        return {"state": "invalid", "problem": "author_invalid"}
    out = {"state": "valid", "problem": None, "author": note["author"], "updated_at": note.get("updated_at"),
           "written_for_basis": note.get("answer_basis"), "current_basis": basis, "key": None, "distractors": {}}
    if note.get("key") is not None:
        problem, ev = _check_part(note["key"], q, distractor=False)
        if problem:
            return {"state": "invalid", "problem": problem}
        out["key"] = {"reason": note["key"]["reason"], "evidence": ev}
    dist = note.get("distractors") or {}
    if not isinstance(dist, dict):
        return {"state": "invalid", "problem": "part_invalid"}
    for oid, part in dist.items():
        if oid == cand or oid not in {o["option_id"] for o in q["options"]}:
            return {"state": "invalid", "problem": "option_invalid"}
        problem, ev = _check_part(part, q, distractor=True, polarity=ps._polarity.get(qid))
        if problem:
            return {"state": "invalid", "problem": problem}
        out["distractors"][oid] = {"reason": part["reason"], "category": part["category"], "evidence": ev}
    return out


def read_notes(path, source_id: str) -> dict:
    p = Path(path)
    if not p.exists():
        return {}
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        raise NotesError("notes_unreadable") from None
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA or doc.get("source_id") != source_id \
            or not isinstance(doc.get("notes"), dict):
        raise NotesError("notes_unreadable")
    return doc["notes"]


def note_for(path, ps: PracticeSet, qid: str) -> dict:
    if not path:
        return {"state": "not_configured", "problem": None}
    notes = read_notes(path, ps.source_id)
    if qid not in notes:
        return {"state": "absent", "problem": None}
    return evaluate(ps, qid, notes[qid])


def save_note(path, ps: PracticeSet, qid: str, *, key=None, distractor_option_id=None, distractor=None,
              author: str) -> dict:
    """Validate, merge one question's key part and/or one distractor part into the file, write atomically."""
    if not path:
        raise NotesError("not_configured")
    if not _USER.match(author or ""):
        raise NotesError("author_invalid")
    q = next((v for v in ps.questions if v["question_id"] == qid), None)
    if q is None:
        raise NotesError("question_unknown")
    cand, basis = _candidate(ps, qid)
    if cand is None:
        raise NotesError("no_answer_candidate")
    if key is None and distractor is None:
        raise NotesError("nothing_to_save")
    notes = read_notes(path, ps.source_id)
    old = notes.get(qid)
    keep = old if isinstance(old, dict) and evaluate(ps, qid, old)["state"] == "valid" else None   # stale: dropped
    note = {"question_fingerprint": ps._fingerprints[qid], "answer_option_id": cand, "answer_basis": basis,
            "author": author, "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "key": keep.get("key") if keep else None, "distractors": dict(keep.get("distractors") or {}) if keep else {}}
    if key is not None:
        note["key"] = key
    if distractor is not None:
        if distractor_option_id == cand or distractor_option_id not in {o["option_id"] for o in q["options"]}:
            raise NotesError("option_invalid")
        note["distractors"][distractor_option_id] = distractor
    checked = evaluate(ps, qid, note)
    if checked["state"] != "valid":
        raise NotesError(checked["problem"])
    notes[qid] = note
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(json.dumps({"schema": SCHEMA, "source_id": ps.source_id, "notes": notes}, ensure_ascii=False,
                              indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, p)
    return checked
