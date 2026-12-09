"""Practice records: the learner's checked answers saved by date and session (회차), and a wrong-answer note.

Where: one local directory named by `TEPS_PRACTICE_RECORDS` (no default; tests use temporary directories). The
designed learner database (`docs/DATABASE_SCHEMA.md`: `TEPS_DATA/db/learner.sqlite`) is not used because that data
directory is off limits for this work; the field names follow `sql/learner_schema.sql` (`sessions`, `attempts`) so
the records can be moved there later. The directory must be outside the repository and outside the DOCX data root
(checked on every call), so personal records never land in Git or in the staged source data.

Layout: `<dir>/<source_id>/<session_id>.json`, schema `teps-practice-records/1`:
    {"schema", "source_id", "session_id", "mode": "verified"|"provisional", "started_at", "attempts": [attempt]}
    attempt = {"attempt_id", "question_id", "question_fingerprint", "answer_option_id", "answer_basis",
               "chosen_option_id", "is_correct", "answered_at"}
Only IDs, labels' option ids, results and times are stored: no passage, stem, option or analysis text.

Learner-chosen reasons (B20): a session may carry `"reasons": [reason]`, APPEND-ONLY:
    reason = {"reason_id", "attempt_id", "question_id", "choice", "ai_candidates", "chosen_at"}
`choice` is what the LEARNER picked as the main reason for one wrong attempt: an A2 category that the AI analysis
offered for the chosen option at that time, or a hold value — `unsure` (잘 모르겠음) or `not_listed` (제시된 유형과
다름). `ai_candidates` is the server's snapshot of what the AI offered (never sent by the client), stored apart from
the choice. A later choice for the same attempt is a NEW reason record; the latest one counts, nothing is
overwritten. Statistics count only learner-picked categories; AI candidates alone never count, holds and attempts
without a choice are reported separately, and DOCX-mark (provisional) scoring is kept apart from verified scoring.

Session results and wrong-answer retry (B22): a session's result counts each question by its LATEST attempt in that
session, verified scoring apart from DOCX-mark (provisional) scoring; planned questions without an attempt are
"unanswered" and are not scored. A retry session is a new planned session whose plan holds exactly the questions
whose latest attempt in the source session is wrong, in the source order, with `"origin": {"kind": "retry_wrong",
"session_id": source}`. It records new attempts (and, for new misses, new learner reasons) like any session; the
source session is never changed, and with no wrong answers no session is created (`no_wrong_answers`).

Planned sessions (B19): a session may carry `"plan": {"question_ids": [...], "requested": n, "available": m}` (the
`session_questions` and `requested_size` of `sql/learner_schema.sql`). The server draws the questions at random
(`secrets.SystemRandom`) from the scorable questions of the mode that have NO recorded attempt in any session
("unattempted"), without repeats, fixes their order in the session file, and only takes as many as remain: it never
tops a short plan up with attempted questions, and with none left it refuses (`no_unattempted_questions`). A planned
session accepts attempts only for its own questions. Sessions without a plan (free practice and "다시 풀기" from the
wrong-answer note) keep working as before, so a question can always be answered again on purpose.

An attempt is recorded only for a SCORED check, recomputed here with `backend.practice.check_answer` (the client's
claim is never trusted); unscored answers are not recorded. `answer_option_id`/`answer_basis` are snapshots: a
DOCX-mark candidate stays `docx_marker` (provisional) in the record. Writes are atomic (temporary file + replace)
and touch only the session file; staging, registry, decision log and answers are never written.
"""

from __future__ import annotations

import json
import os
import re
import secrets
from datetime import datetime
from pathlib import Path

from backend.practice import MODES, PROVISIONAL_BASIS, SCORED_STATUS, PracticeError, PracticeSet, check_answer

SCHEMA = "teps-practice-records/1"
API = "teps-backend-practice-records/1"
REPO_ROOT = Path(__file__).resolve().parents[1]
_SESSION = re.compile(r"^ses_\d{8}T\d{6}_[0-9a-f]{6}$")
HOLDS = ("unsure", "not_listed")
_REASON_KEYS = {"reason_id", "attempt_id", "question_id", "choice", "ai_candidates", "chosen_at"}
_ATTEMPT_KEYS = {"attempt_id", "question_id", "question_fingerprint", "answer_option_id", "answer_basis",
                 "chosen_option_id", "is_correct", "answered_at"}


class RecordsError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="microseconds")


def _inside(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def records_dir(path, ps: PracticeSet, practice_root=None) -> Path:
    """The source's record directory after the location checks (not created here)."""
    if not path:
        raise RecordsError("not_configured")
    base = Path(path).resolve()
    if _inside(base, REPO_ROOT) or (practice_root is not None and _inside(base, Path(practice_root).resolve())):
        raise RecordsError("records_location_invalid")
    return base / ps.source_id


def _plan_ok(plan) -> bool:
    if plan is None:
        return True
    if not isinstance(plan, dict) or set(plan) != {"question_ids", "requested", "available"}:
        return False
    ids = plan["question_ids"]
    return (isinstance(ids, list) and all(isinstance(x, str) for x in ids) and len(set(ids)) == len(ids) and ids
            and all(isinstance(plan[k], int) and not isinstance(plan[k], bool) for k in ("requested", "available"))
            and 1 <= len(ids) <= min(plan["requested"], plan["available"]))


def _reasons_ok(doc: dict) -> bool:
    from backend.error_analysis import TAXONOMY
    rs = doc.get("reasons")
    if rs is None:
        return True
    if not isinstance(rs, list):
        return False
    wrong = {a["attempt_id"]: a["question_id"] for a in doc.get("attempts", []) if isinstance(a, dict)
             and a.get("is_correct") is False}
    for r in rs:
        if not isinstance(r, dict) or set(r) != _REASON_KEYS or wrong.get(r["attempt_id"]) != r["question_id"]:
            return False
        cands = r["ai_candidates"]
        if not isinstance(cands, list) or any(c not in TAXONOMY for c in cands):
            return False
        if r["choice"] not in HOLDS and r["choice"] not in cands:
            return False
    return True


def _origin_ok(doc: dict) -> bool:
    o = doc.get("origin")
    if o is None:
        return True
    return (isinstance(o, dict) and set(o) == {"kind", "session_id"} and o["kind"] == "retry_wrong"
            and bool(_SESSION.match(str(o["session_id"]))) and o["session_id"] != doc.get("session_id")
            and bool(doc.get("plan")))


def _read(p: Path, source_id: str) -> dict:
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        raise RecordsError("records_unreadable") from None
    if (not isinstance(doc, dict) or doc.get("schema") != SCHEMA or doc.get("source_id") != source_id
            or not _SESSION.match(str(doc.get("session_id"))) or p.stem != doc["session_id"]
            or doc.get("mode") not in MODES or not isinstance(doc.get("attempts"), list)
            or any(not isinstance(a, dict) or set(a) != _ATTEMPT_KEYS for a in doc["attempts"])
            or not _plan_ok(doc.get("plan")) or not _reasons_ok(doc) or not _origin_ok(doc)):
        raise RecordsError("records_unreadable")
    return doc


def _write(p: Path, doc: dict) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, p)


def _sessions(d: Path, source_id: str) -> list[dict]:
    if not d.is_dir():
        return []
    docs = [_read(p, source_id) for p in d.iterdir() if p.suffix == ".json" and not p.name.startswith(".")]
    return sorted(docs, key=lambda s: (s["started_at"], s["session_id"]))


MAX_COUNT = 200


def _scorable(ps: PracticeSet, mode: str) -> list[str]:
    """Question ids that can be scored in this mode, in document order."""
    return [q["question_id"] for q in ps.questions
            if q["question_id"] in ps._answers or (mode == "provisional" and q["question_id"] in ps._provisional)]


def _attempted(d: Path, source_id: str) -> set:
    return {a["question_id"] for s in _sessions(d, source_id) for a in s["attempts"]}


def plan_options(path, ps: PracticeSet, mode: str, *, practice_root=None) -> dict:
    """How many questions a new planned session can draw: scorable in this mode and never attempted."""
    if mode not in MODES:
        raise PracticeError("mode_invalid")
    d = records_dir(path, ps, practice_root)
    scorable = _scorable(ps, mode)
    attempted = _attempted(d, ps.source_id)
    remaining = [q for q in scorable if q not in attempted]
    return {"api": API, "status": "ok", "mode": mode, "questions": len(ps.questions), "scorable": len(scorable),
            "attempted": sum(1 for q in scorable if q in attempted), "remaining": len(remaining)}


def start_session(path, ps: PracticeSet, mode: str, *, count=None, practice_root=None) -> dict:
    """A new session. With `count`, a planned session of up to `count` random unattempted questions."""
    if mode not in MODES:
        raise PracticeError("mode_invalid")
    d = records_dir(path, ps, practice_root)
    plan = None
    if count is not None:
        if not isinstance(count, int) or isinstance(count, bool) or not 1 <= count <= MAX_COUNT:
            raise RecordsError("count_invalid")
        attempted = _attempted(d, ps.source_id)
        pool = [q for q in _scorable(ps, mode) if q not in attempted]
        if not pool:
            raise RecordsError("no_unattempted_questions")
        picked = secrets.SystemRandom().sample(pool, min(count, len(pool)))
        plan = {"question_ids": picked, "requested": count, "available": len(pool)}
    now = datetime.now().astimezone()
    sid = f"ses_{now.strftime('%Y%m%dT%H%M%S')}_{secrets.token_hex(3)}"
    doc = {"schema": SCHEMA, "source_id": ps.source_id, "session_id": sid, "mode": mode,
           "started_at": now.isoformat(timespec="microseconds"), "attempts": []}
    if plan:
        doc["plan"] = plan
    _write(d / f"{sid}.json", doc)
    out = {"api": API, "status": "ok", "session_id": sid, "mode": mode, "started_at": doc["started_at"]}
    if plan:
        out.update(planned=len(plan["question_ids"]), requested=count, available=plan["available"])
    return out


def session_plan(path, ps: PracticeSet, session_id: str, *, practice_root=None) -> dict:
    """The fixed question order of a planned session and which of them this session has answered."""
    d = records_dir(path, ps, practice_root)
    if not isinstance(session_id, str) or not _SESSION.match(session_id) or not (d / f"{session_id}.json").is_file():
        raise RecordsError("session_unknown")
    doc = _read(d / f"{session_id}.json", ps.source_id)
    if not doc.get("plan"):
        raise RecordsError("session_not_planned")
    answered = {a["question_id"] for a in doc["attempts"]}
    known = {q["question_id"] for q in ps.questions}
    ids = doc["plan"]["question_ids"]
    reasons = _latest_reasons(doc)
    last = {}
    for a in doc["attempts"]:
        last[a["question_id"]] = a
    origin = doc.get("origin")
    if origin:
        ordinals = {x["session_id"]: i for i, x in enumerate(_sessions(d, ps.source_id), start=1)}
        origin = dict(origin, ordinal=ordinals.get(origin["session_id"]))
    return {"api": API, "status": "ok", "session_id": session_id, "mode": doc["mode"], "origin": origin,
            "started_at": doc["started_at"], "requested": doc["plan"]["requested"],
            "available": doc["plan"]["available"], "question_ids": ids,
            "answered": [q for q in ids if q in answered], "missing": [q for q in ids if q not in known],
            "last_attempts": {qid: {"attempt_id": a["attempt_id"], "chosen_option_id": a["chosen_option_id"],
                                    "is_correct": a["is_correct"],
                                    "reason": None if a["attempt_id"] not in reasons
                                    else _reason_view(reasons[a["attempt_id"]])}
                              for qid, a in last.items()}}


def record_attempt(path, ps: PracticeSet, session_id: str, question_id: str, option_id: str, mode: str, *,
                   practice_root=None) -> dict:
    d = records_dir(path, ps, practice_root)
    if not isinstance(session_id, str) or not _SESSION.match(session_id):
        raise RecordsError("session_unknown")
    p = d / f"{session_id}.json"
    if not p.is_file():
        raise RecordsError("session_unknown")
    doc = _read(p, ps.source_id)
    if doc["mode"] != mode:
        raise RecordsError("mode_mismatch")
    if doc.get("plan") and question_id not in doc["plan"]["question_ids"]:
        raise RecordsError("question_not_in_session")
    result = check_answer(ps, question_id, option_id, mode)          # raises for unknown question/option
    if not result["scored"]:
        raise PracticeError("not_scored")
    attempt = {"attempt_id": f"att_{secrets.token_hex(8)}", "question_id": question_id,
               "question_fingerprint": ps._fingerprints.get(question_id),
               "answer_option_id": result["correct_option_id"],
               "answer_basis": PROVISIONAL_BASIS if result.get("provisional") else SCORED_STATUS,
               "chosen_option_id": option_id, "is_correct": bool(result["correct"]), "answered_at": _now()}
    doc["attempts"].append(attempt)
    _write(p, doc)
    return {"api": API, "status": "ok", "session_id": session_id, "attempt_id": attempt["attempt_id"],
            "attempts": len(doc["attempts"])}


def _question_index(ps: PracticeSet) -> dict:
    return {q["question_id"]: q for q in ps.questions}


def _label(q: dict | None, oid: str | None) -> str | None:
    if q is None:
        return None
    return next((o["label"] for o in q["options"] if o["option_id"] == oid), None)


def _attempt_view(ps: PracticeSet, qx: dict, a: dict, reason: dict | None = None) -> dict:
    q = qx.get(a["question_id"])
    return {"attempt_id": a["attempt_id"], "question_id": a["question_id"],
            "reason": None if reason is None else _reason_view(reason),
            "number": q["number"] if q else None, "question_type": q["question_type"] if q else None,
            "chosen_label": _label(q, a["chosen_option_id"]), "answer_label": _label(q, a["answer_option_id"]),
            "is_correct": a["is_correct"], "answer_basis": a["answer_basis"],
            "provisional": a["answer_basis"] == PROVISIONAL_BASIS, "answered_at": a["answered_at"],
            "question_state": ("missing" if q is None else
                               "changed" if a["question_fingerprint"] != ps._fingerprints.get(a["question_id"])
                               else "current")}


def _summary(s: dict, ordinal: int) -> dict:
    att = s["attempts"]
    plan = s.get("plan")
    return {"session_id": s["session_id"], "ordinal": ordinal, "date": s["started_at"][:10],
            "origin": s.get("origin"),
            "planned": len(plan["question_ids"]) if plan else None,
            "planned_answered": len({a["question_id"] for a in att} & set(plan["question_ids"])) if plan else None,
            "started_at": s["started_at"], "mode": s["mode"],
            "last_answered_at": att[-1]["answered_at"] if att else None,
            "attempts": len(att), "questions": len({a["question_id"] for a in att}),
            "correct": sum(1 for a in att if a["is_correct"]), "wrong": sum(1 for a in att if not a["is_correct"]),
            "provisional": sum(1 for a in att if a["answer_basis"] == PROVISIONAL_BASIS)}


def list_sessions(path, ps: PracticeSet, *, practice_root=None) -> dict:
    """Sessions newest first, each with its 회차 (1 = first session ever for this source) and counts."""
    d = records_dir(path, ps, practice_root)
    ss = _sessions(d, ps.source_id)
    out = [_summary(s, i) for i, s in enumerate(ss, start=1)]
    return {"api": API, "status": "ok", "source_id": ps.source_id, "sessions": list(reversed(out))}


def session_detail(path, ps: PracticeSet, session_id: str, *, practice_root=None) -> dict:
    d = records_dir(path, ps, practice_root)
    ss = _sessions(d, ps.source_id)
    idx = next((i for i, s in enumerate(ss) if s["session_id"] == session_id), None)
    if idx is None:
        raise RecordsError("session_unknown")
    qx = _question_index(ps)
    s = ss[idx]
    return {"api": API, "status": "ok", "session": _summary(s, idx + 1),
            "attempts": [_attempt_view(ps, qx, a, _latest_reasons(s).get(a["attempt_id"])) for a in s["attempts"]]}


def wrong_note(path, ps: PracticeSet, *, practice_root=None) -> dict:
    """Questions whose LATEST recorded attempt (over all sessions) is wrong, newest first, with how often they were
    answered and missed. A later correct attempt removes a question from the note."""
    d = records_dir(path, ps, practice_root)
    ss = _sessions(d, ps.source_id)
    qx = _question_index(ps)
    latest, counts = {}, {}
    for i, s in enumerate(ss, start=1):
        for j, a in enumerate(s["attempts"]):
            c = counts.setdefault(a["question_id"], {"attempts": 0, "wrong": 0})
            c["attempts"] += 1
            c["wrong"] += 0 if a["is_correct"] else 1
            order = (a["answered_at"], i, j)                    # ties (same instant) fall back to record order
            prev = latest.get(a["question_id"])
            if prev is None or order >= prev[0]:
                latest[a["question_id"]] = (order, a, s["mode"])
    items = []
    for qid, ((_t, ordinal, _j), a, mode) in latest.items():
        if a["is_correct"]:
            continue
        v = _attempt_view(ps, qx, a)
        v.update({"session_ordinal": ordinal, "mode": mode, **{f"total_{k}": n for k, n in counts[qid].items()}})
        items.append(v)
    items.sort(key=lambda v: v["answered_at"], reverse=True)
    return {"api": API, "status": "ok", "source_id": ps.source_id, "items": items}


# ------------------------------------------------------------------ B20: learner-chosen reasons for wrong attempts

def _session_doc(d: Path, session_id: str, source_id: str) -> tuple[Path, dict]:
    if not isinstance(session_id, str) or not _SESSION.match(session_id) or not (d / f"{session_id}.json").is_file():
        raise RecordsError("session_unknown")
    p = d / f"{session_id}.json"
    return p, _read(p, source_id)


def _ai_candidates(ps: PracticeSet, a: dict, ai_path) -> tuple[list[str], str]:
    """What the AI analysis offers NOW for this attempt's chosen option: (trap codes, state)."""
    from backend.ai_analysis import analysis_for
    if a["question_fingerprint"] != ps._fingerprints.get(a["question_id"]):
        return [], "question_changed"
    ai = analysis_for(ai_path, ps, a["question_id"])
    if ai["state"] != "valid":
        return [], ai["state"]
    if ai["agrees_with_candidate"] is False:
        return [], "explanations_withheld"
    o = ai["options"].get(a["chosen_option_id"])
    if not o or o["assessment"] != "does_not_fit":
        return [], "no_candidates_for_option"
    return list(o["traps"]), ("needs_review" if ai["status"] == "needs_review" else "analysed")


def _latest_reasons(doc: dict) -> dict:
    out = {}
    for r in doc.get("reasons") or []:
        out[r["attempt_id"]] = r                    # file order is append order: the last one wins
    return out


def _wrong_attempt(doc: dict, attempt_id: str) -> dict:
    a = next((x for x in doc["attempts"] if x["attempt_id"] == attempt_id), None)
    if a is None:
        raise RecordsError("attempt_unknown")
    if a["is_correct"]:
        raise RecordsError("attempt_not_wrong")
    return a


def reason_options(path, ps: PracticeSet, session_id: str, attempt_id: str, *, ai_path=None,
                   practice_root=None) -> dict:
    """The choices offered for one wrong attempt: the AI candidates (labelled as such) plus the two holds, and the
    learner's current choice if any."""
    from backend.error_analysis import TAXONOMY
    d = records_dir(path, ps, practice_root)
    _p, doc = _session_doc(d, session_id, ps.source_id)
    a = _wrong_attempt(doc, attempt_id)
    cands, state = _ai_candidates(ps, a, ai_path)
    cur = _latest_reasons(doc).get(attempt_id)
    return {"api": API, "status": "ok", "session_id": session_id, "attempt_id": attempt_id,
            "question_id": a["question_id"], "answer_basis": a["answer_basis"],
            "provisional": a["answer_basis"] == PROVISIONAL_BASIS, "ai_state": state,
            "ai_candidates": [{"code": c, "label": TAXONOMY[c], "source": "ai"} for c in cands],
            "holds": [{"code": "unsure", "label": "잘 모르겠음"}, {"code": "not_listed", "label": "제시된 유형과 다름"}],
            "current": None if cur is None else _reason_view(cur)}


def _reason_view(r: dict) -> dict:
    from backend.error_analysis import TAXONOMY
    return {"choice": r["choice"], "label": TAXONOMY.get(r["choice"]) or
            {"unsure": "잘 모르겠음", "not_listed": "제시된 유형과 다름"}[r["choice"]],
            "is_hold": r["choice"] in HOLDS, "chosen_at": r["chosen_at"], "source": "learner",
            "ai_candidates": list(r["ai_candidates"])}


def record_reason(path, ps: PracticeSet, session_id: str, attempt_id: str, choice: str, *, ai_path=None,
                  practice_root=None) -> dict:
    """Append the learner's choice for one wrong attempt (never overwrites an earlier choice)."""
    d = records_dir(path, ps, practice_root)
    p, doc = _session_doc(d, session_id, ps.source_id)
    a = _wrong_attempt(doc, attempt_id)
    cands, _state = _ai_candidates(ps, a, ai_path)
    if not isinstance(choice, str) or (choice not in HOLDS and choice not in cands):
        raise RecordsError("reason_invalid")
    r = {"reason_id": f"rsn_{secrets.token_hex(8)}", "attempt_id": attempt_id, "question_id": a["question_id"],
         "choice": choice, "ai_candidates": cands, "chosen_at": _now()}
    doc.setdefault("reasons", []).append(r)
    _write(p, doc)
    return {"api": API, "status": "ok", "reason_id": r["reason_id"], "current": _reason_view(r),
            "history": sum(1 for x in doc["reasons"] if x["attempt_id"] == attempt_id)}


def reason_stats(path, ps: PracticeSet, *, ai_path=None, practice_root=None) -> dict:
    """Counts per scoring basis (verified apart from docx_marker). Unit: one wrong ATTEMPT. Learner-picked categories
    are the only numerator; the share denominator is the wrong attempts with a picked category; holds and attempts
    without a choice are counted on their own. AI candidates are reported in a separate block and never added."""
    from backend.ai_analysis import analysis_for
    d = records_dir(path, ps, practice_root)
    qx = _question_index(ps)
    kinds = {}

    def kind(qid):
        if qid not in kinds:
            ai = analysis_for(ai_path, ps, qid) if qid in qx else {"state": "missing"}
            kinds[qid] = ai.get("question_kind") if ai["state"] == "valid" else None
        return kinds[qid]

    def empty():
        return {"wrong_attempts": 0, "picked": 0, "held": {h: 0 for h in HOLDS}, "unselected": 0,
                "by_category": {}, "by_question_type": {}, "by_ai_kind": {},
                "ai": {"attempts_with_candidates": 0, "candidate_mentions": {}}}
    out = {SCORED_STATUS: empty(), PROVISIONAL_BASIS: empty()}
    for s in _sessions(d, ps.source_id):
        latest = _latest_reasons(s)
        for a in s["attempts"]:
            if a["is_correct"]:
                continue
            b = out[a["answer_basis"]]
            b["wrong_attempts"] += 1
            q = qx.get(a["question_id"])
            qt = q["question_type"] if q else "missing"
            t = b["by_question_type"].setdefault(qt, {"wrong_attempts": 0, "picked": 0, "by_category": {}})
            t["wrong_attempts"] += 1
            r = latest.get(a["attempt_id"])
            if r is not None and r["ai_candidates"]:
                b["ai"]["attempts_with_candidates"] += 1
                for c in r["ai_candidates"]:
                    b["ai"]["candidate_mentions"][c] = b["ai"]["candidate_mentions"].get(c, 0) + 1
            if r is None:
                b["unselected"] += 1
            elif r["choice"] in HOLDS:
                b["held"][r["choice"]] += 1
            else:
                b["picked"] += 1
                b["by_category"][r["choice"]] = b["by_category"].get(r["choice"], 0) + 1
                t["picked"] += 1
                t["by_category"][r["choice"]] = t["by_category"].get(r["choice"], 0) + 1
                k = kind(a["question_id"]) or "unknown"
                kk = b["by_ai_kind"].setdefault(k, {})
                kk[r["choice"]] = kk.get(r["choice"], 0) + 1
    from backend.error_analysis import TAXONOMY
    return {"api": API, "status": "ok", "source_id": ps.source_id, "labels": TAXONOMY,
            "unit": "wrong_attempt", "share_denominator": "picked",
            "bases": {"verified": out[SCORED_STATUS], "provisional": out[PROVISIONAL_BASIS]}}


# ------------------------------------------------------------------ B22: session results and wrong-answer retry

def _latest_per_question(doc: dict) -> dict:
    last = {}
    for a in doc["attempts"]:
        last[a["question_id"]] = a                  # append order: the last attempt of the session counts
    return last


def _order(doc: dict) -> list[str]:
    """The session's question order: its plan, else the order of first attempts."""
    if doc.get("plan"):
        return list(doc["plan"]["question_ids"])
    seen = []
    for a in doc["attempts"]:
        if a["question_id"] not in seen:
            seen.append(a["question_id"])
    return seen


def _wrong_ids(doc: dict) -> list[str]:
    last = _latest_per_question(doc)
    return [q for q in _order(doc) if q in last and not last[q]["is_correct"]]


def session_result(path, ps: PracticeSet, session_id: str, *, practice_root=None) -> dict:
    """One session's result. Unit: question, by its latest attempt in this session. Verified and provisional
    (DOCX-mark) results are counted apart and never added together; planned questions without an attempt are
    `unanswered` and not scored. The wrong list carries the learner's own reason for that attempt, if any."""
    d = records_dir(path, ps, practice_root)
    ss = _sessions(d, ps.source_id)
    idx = next((i for i, x in enumerate(ss) if x["session_id"] == session_id), None)
    if idx is None:
        raise RecordsError("session_unknown")
    doc = ss[idx]
    qx = _question_index(ps)
    last = _latest_per_question(doc)
    reasons = _latest_reasons(doc)
    order = _order(doc)
    counts = {SCORED_STATUS: {"correct": 0, "wrong": 0}, PROVISIONAL_BASIS: {"correct": 0, "wrong": 0}}
    for qid in order:
        a = last.get(qid)
        if a is not None:
            counts[a["answer_basis"]]["correct" if a["is_correct"] else "wrong"] += 1
    wrong = [_attempt_view(ps, qx, last[q], reasons.get(last[q]["attempt_id"])) for q in _wrong_ids(doc)]
    children = [_summary(x, i) for i, x in enumerate(ss, start=1)
                if (x.get("origin") or {}).get("session_id") == session_id]
    origin = doc.get("origin")
    if origin:
        origin = dict(origin, ordinal=next((i for i, x in enumerate(ss, start=1)
                                            if x["session_id"] == origin["session_id"]), None))
    return {"api": API, "status": "ok", "session": _summary(doc, idx + 1), "origin": origin,
            "unit": "question_latest_attempt",
            "total": len(order), "answered": sum(1 for q in order if q in last),
            "unanswered": sum(1 for q in order if q not in last),
            "missing_questions": sum(1 for q in order if q not in qx),
            "results": {"verified": counts[SCORED_STATUS], "provisional": counts[PROVISIONAL_BASIS]},
            "reasons": {"picked": sum(1 for w in wrong if w["reason"] and not w["reason"]["is_hold"]),
                        "held": sum(1 for w in wrong if w["reason"] and w["reason"]["is_hold"]),
                        "unselected": sum(1 for w in wrong if not w["reason"])},
            "wrong": wrong, "retry_sessions": children}


def start_retry_session(path, ps: PracticeSet, session_id: str, *, practice_root=None) -> dict:
    """A new planned session with exactly the source session's wrong questions, in the source order."""
    d = records_dir(path, ps, practice_root)
    _p, src = _session_doc(d, session_id, ps.source_id)
    ids = [q for q in _wrong_ids(src) if q in _question_index(ps)]
    if not ids:
        raise RecordsError("no_wrong_answers")
    now = datetime.now().astimezone()
    sid = f"ses_{now.strftime('%Y%m%dT%H%M%S')}_{secrets.token_hex(3)}"
    doc = {"schema": SCHEMA, "source_id": ps.source_id, "session_id": sid, "mode": src["mode"],
           "started_at": now.isoformat(timespec="microseconds"), "attempts": [],
           "plan": {"question_ids": ids, "requested": len(ids), "available": len(ids)},
           "origin": {"kind": "retry_wrong", "session_id": session_id}}
    _write(d / f"{sid}.json", doc)
    return {"api": API, "status": "ok", "session_id": sid, "mode": doc["mode"], "started_at": doc["started_at"],
            "planned": len(ids), "origin": doc["origin"]}
