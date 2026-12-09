"""Answer review, second learning slice: the user confirms the source answer mark of one question at a time.

Uses only the existing Registry v2 procedure: `DocxWorkspace.record_decision(verify_answer, …)` appends one
`answer_verified` line to the source's DOCX decision log (backup -> log -> registry checkpoint, §7.2, DL-8), bound to
the record's answer hash. No new answer state, no new log format, no staging record is rewritten. The practice page
then reads the answer as verified through the existing carry-over (`backend.practice.load_current`).

Rules (fail-closed, fixed ASCII codes, no text or paths in errors):
- `review_items` is read-only. It lists every question with its current answer status; only for `review_required`
  questions does it add the CANDIDATE answer (the option the DOCX answer mark points to, plus the mark kind). It is
  labelled unverified and is never used for scoring until verified;
- `verify` writes only after an explicit confirmation from the caller (`confirm is True`) and only when the option the
  user saw (`option_id`) is still the record's candidate answer; one question per call, no bulk verification;
- an already verified question, an unknown question, a changed candidate, a refused workspace (WS-2/WS-2a, lock) or a
  failed write is refused; nothing is written in any of those cases except what the workspace itself rolls forward.
"""

from __future__ import annotations

from pathlib import Path

from backend.practice import PracticeError, load_current
from pipeline.docx_workspace import DocxWorkspace, DocxWorkspaceError
from pipeline.locks import LockedError
from pipeline.s4_staging import StagingError, verify_answer

API = "teps-backend-answer-review/1"


class ReviewError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _candidate(rec: dict) -> dict | None:
    ans = rec["item"].get("answer") or {}
    if ans.get("status") != "review_required" or not ans.get("option_id"):
        return None
    opt = next((o for o in rec["item"]["options"] if o["option_id"] == ans["option_id"]), None)
    if opt is None:
        return None
    src = rec["ingest"].get("answer_source") or {}
    return {"option_id": opt["option_id"], "label": opt["label"], "origin": ans.get("origin"),
            "source_kind": src.get("kind"), "marker": src.get("marker"), "verified": False}


def review_items(root, source_id: str) -> dict:
    """Every question in document order with its answer status; the candidate only while it is unverified."""
    try:
        seq, passages, questions = load_current(root, source_id)
    except PracticeError as e:
        raise ReviewError(e.code) from None
    items = []
    for n, rec in enumerate(questions, start=1):
        item, ref = rec["item"], rec["ingest"]["source_ref"]
        p = passages[item["passage_id"]]
        status = (item.get("answer") or {}).get("status") or "absent"
        items.append({"number": n, "question_id": item["question_id"], "group_ordinal": ref["group_ordinal"],
                      "question_ordinal": ref.get("question_ordinal"),
                      "passage": {"passage_id": p["passage_id"], "text": p["text"]}, "stem": item["stem"],
                      "options": [{"option_id": o["option_id"], "label": o["label"], "text": o["text"]}
                                  for o in item["options"]],
                      "answer_status": status,
                      "requires_human_review": bool(rec["ingest"].get("requires_human_review")),
                      "candidate": _candidate(rec)})
    counts = {"questions": len(items), "verified": sum(i["answer_status"] == "verified" for i in items),
              "review_required": sum(i["answer_status"] == "review_required" for i in items)}
    return {"api": API, "status": "ok", "error": None, "source_id": source_id, "doc_seq": seq, "counts": counts,
            "items": items}


def verify(root, source_id: str, question_id: str, option_id: str, *, confirm: bool, actor: str,
           test_mode: bool = False) -> dict:
    """Record the user's verification of one question's candidate answer through the existing workspace."""
    if confirm is not True:
        raise ReviewError("not_confirmed")
    if not isinstance(question_id, str) or not isinstance(option_id, str):
        raise ReviewError("request_invalid")
    try:
        with DocxWorkspace(Path(root), source_id, test_mode=test_mode) as w:
            try:
                seq, passages, questions = load_current(root, source_id)
            except PracticeError as e:
                raise ReviewError(e.code) from None
            rec = next((q for q in questions if q["item"]["question_id"] == question_id), None)
            if rec is None:
                raise ReviewError("question_unknown")
            ans = rec["item"].get("answer") or {}
            if ans.get("status") == "verified":
                raise ReviewError("already_verified")
            if ans.get("status") != "review_required":
                raise ReviewError("not_reviewable")
            if ans.get("option_id") != option_id:
                raise ReviewError("candidate_changed")
            passage = passages[rec["item"]["passage_id"]]
            try:
                out, line = w.record_decision(verify_answer, rec, passage, actor=actor)
            except (StagingError, DocxWorkspaceError):
                raise ReviewError("registry_refused") from None
            if line is None:
                raise ReviewError("already_verified")
            if out["item"]["answer"]["status"] != "verified":
                raise ReviewError("registry_refused")
            decision_id = line["id"]
    except ReviewError:
        raise
    except DocxWorkspaceError:
        raise ReviewError("workspace_refused") from None
    except LockedError:
        raise ReviewError("workspace_busy") from None
    except Exception:  # noqa: BLE001 - lock held by another process, write failure, …: fixed code only
        raise ReviewError("registry_write_failed") from None
    return {"api": API, "status": "ok", "question_id": question_id, "answer_status": "verified",
            "decision_id": decision_id}
