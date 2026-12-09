"""Practice records by date and session (회차) and the wrong-answer note (backend/practice_records.py). Synthetic DOCX,
temporary roots and temporary record directories only; nothing outside them is written."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from backend import practice as P
from backend import practice_records as R
from tests.test_backend_practice import SRC, USER, staged, staging_dir  # noqa: F401  (fixture re-export)

FRONT = Path(__file__).resolve().parents[1] / "frontend"


def files(root):
    return sorted((p.relative_to(root).as_posix(), p.stat().st_size, p.stat().st_mtime_ns)
                  for p in root.rglob("*") if p.is_file())


def setup(staged):
    root, recs, _ = staged
    ps = P.load_practice_set(root, SRC)
    q = ps.questions[0]
    cand = ps._provisional[q["question_id"]]
    wrong = next(o["option_id"] for o in q["options"] if o["option_id"] != cand)
    return root, ps, q, cand, wrong


def test_sessions_attempts_and_wrong_note(staged, tmp_path):
    root, ps, q, cand, wrong = setup(staged)
    rec = tmp_path / "records"
    before = files(root)
    s1 = R.start_session(rec, ps, "provisional", practice_root=root)
    R.record_attempt(rec, ps, s1["session_id"], q["question_id"], wrong, "provisional", practice_root=root)
    q2 = ps.questions[1]
    R.record_attempt(rec, ps, s1["session_id"], q2["question_id"], ps._provisional[q2["question_id"]],
                     "provisional", practice_root=root)
    assert files(root) == before                                            # staging/registry/log untouched
    lst = R.list_sessions(rec, ps, practice_root=root)["sessions"]
    assert len(lst) == 1 and lst[0]["ordinal"] == 1 and lst[0]["correct"] == 1 and lst[0]["wrong"] == 1
    assert lst[0]["provisional"] == 2 and lst[0]["date"] == lst[0]["started_at"][:10]
    d = R.session_detail(rec, ps, s1["session_id"], practice_root=root)
    a = d["attempts"][0]
    assert a["number"] == 1 and a["is_correct"] is False and a["provisional"] is True
    assert a["answer_basis"] == "docx_marker" and a["question_state"] == "current"
    note = R.wrong_note(rec, ps, practice_root=root)["items"]
    assert [x["question_id"] for x in note] == [q["question_id"]]
    assert note[0]["total_wrong"] == 1 and note[0]["session_ordinal"] == 1
    # a second session: the question is answered correctly and leaves the note
    s2 = R.start_session(rec, ps, "provisional", practice_root=root)
    R.record_attempt(rec, ps, s2["session_id"], q["question_id"], cand, "provisional", practice_root=root)
    assert R.wrong_note(rec, ps, practice_root=root)["items"] == []
    lst = R.list_sessions(rec, ps, practice_root=root)["sessions"]
    assert [s["ordinal"] for s in lst] == [2, 1]


def test_records_hold_no_question_text(staged, tmp_path):
    root, ps, q, cand, wrong = setup(staged)
    rec = tmp_path / "records"
    s = R.start_session(rec, ps, "provisional", practice_root=root)
    R.record_attempt(rec, ps, s["session_id"], q["question_id"], wrong, "provisional", practice_root=root)
    raw = (rec / SRC / f"{s['session_id']}.json").read_text(encoding="utf-8")
    for text in [q["passage"]["text"], q["stem"]] + [o["text"] for o in q["options"]]:
        if text.strip():
            assert text not in raw
    doc = json.loads(raw)
    assert doc["schema"] == R.SCHEMA and set(doc["attempts"][0]) == R._ATTEMPT_KEYS


def test_unscored_answers_and_bad_requests_write_nothing(staged, tmp_path):
    root, ps, q, cand, wrong = setup(staged)
    rec = tmp_path / "records"
    s = R.start_session(rec, ps, "verified", practice_root=root)
    p = rec / SRC / f"{s['session_id']}.json"
    before = p.read_bytes()
    with pytest.raises(P.PracticeError, match="not_scored"):                 # nothing verified in the fixture
        R.record_attempt(rec, ps, s["session_id"], q["question_id"], cand, "verified", practice_root=root)
    with pytest.raises(R.RecordsError, match="mode_mismatch"):
        R.record_attempt(rec, ps, s["session_id"], q["question_id"], cand, "provisional", practice_root=root)
    with pytest.raises(R.RecordsError, match="session_unknown"):
        R.record_attempt(rec, ps, "ses_20260101T000000_abcdef", q["question_id"], cand, "verified",
                         practice_root=root)
    with pytest.raises(R.RecordsError, match="session_unknown"):
        R.record_attempt(rec, ps, "../x", q["question_id"], cand, "verified", practice_root=root)
    with pytest.raises(P.PracticeError, match="option_unknown"):
        R.record_attempt(rec, ps, s["session_id"], q["question_id"], "nope", "verified", practice_root=root)
    with pytest.raises(P.PracticeError, match="mode_invalid"):
        R.start_session(rec, ps, "other", practice_root=root)
    assert p.read_bytes() == before


def test_location_must_be_outside_repo_and_data_root(staged, tmp_path):
    root, ps, q, cand, wrong = setup(staged)
    with pytest.raises(R.RecordsError, match="not_configured"):
        R.start_session(None, ps, "provisional", practice_root=root)
    with pytest.raises(R.RecordsError, match="records_location_invalid"):
        R.start_session(root / "records", ps, "provisional", practice_root=root)
    with pytest.raises(R.RecordsError, match="records_location_invalid"):
        R.records_dir(R.REPO_ROOT / "tmp_records", ps, root)
    assert not (root / "records").exists()


def test_changed_question_and_damaged_file(staged, tmp_path):
    root, ps, q, cand, wrong = setup(staged)
    rec = tmp_path / "records"
    s = R.start_session(rec, ps, "provisional", practice_root=root)
    R.record_attempt(rec, ps, s["session_id"], q["question_id"], wrong, "provisional", practice_root=root)
    p = rec / SRC / f"{s['session_id']}.json"
    doc = json.loads(p.read_text(encoding="utf-8"))
    doc["attempts"][0]["question_fingerprint"] = "0" * 64
    p.write_text(json.dumps(doc), encoding="utf-8")
    assert R.wrong_note(rec, ps, practice_root=root)["items"][0]["question_state"] == "changed"
    p.write_text("{broken", encoding="utf-8")
    with pytest.raises(R.RecordsError, match="records_unreadable"):
        R.list_sessions(rec, ps, practice_root=root)


# ------------------------------------------------------------------ pages and API

PJS = (FRONT / "practice" / "app.js").read_text(encoding="utf-8")
RJS = (FRONT / "records" / "app.js").read_text(encoding="utf-8")
RHTML = (FRONT / "records" / "index.html").read_text(encoding="utf-8")


def test_pages_record_and_show_without_storing_in_the_browser():
    assert '"/api/practice/records/session"' in PJS and '"/api/practice/records/attempt"' in PJS
    assert "TEPS_PRACTICE_RECORDS" in PJS and 'PARAMS.get("q")' in PJS
    assert '<script src="/records/app.js"></script>' in RHTML and "오답 노트" in RHTML
    assert "회차" in RJS and "잠정" in RJS and "다시 풀기" in RJS
    for js in (PJS, RJS):
        for forbidden in ("localStorage", "sessionStorage", "innerHTML", "eval("):
            assert forbidden not in js


def test_api_records_flow(staged, tmp_path):
    pytest.importorskip("fastapi")
    pytest.importorskip("multipart")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    from backend import api as A
    root, ps, q, cand, wrong = setup(staged)
    rec = tmp_path / "records"
    c = TestClient(A.create_app(practice=A.PracticeSettings(Path(root), SRC, USER, test_mode=True, records_path=rec)))
    assert c.get("/api/practice/records/status").json()["configured"] is True
    sid = c.post("/api/practice/records/session", json={"mode": "provisional"}).json()["session_id"]
    r = c.post("/api/practice/records/attempt", json={"session_id": sid, "question_id": q["question_id"],
                                                      "option_id": wrong, "mode": "provisional"})
    assert r.status_code == 200 and r.json()["attempts"] == 1
    assert c.get("/api/practice/records/sessions").json()["sessions"][0]["wrong"] == 1
    assert c.get(f"/api/practice/records/sessions/{sid}").json()["attempts"][0]["is_correct"] is False
    assert len(c.get("/api/practice/records/wrong").json()["items"]) == 1
    assert c.get("/api/practice/records/sessions/ses_x").status_code == 404
    r = c.post("/api/practice/records/attempt", json={"session_id": sid, "question_id": q["question_id"],
                                                      "option_id": cand})
    assert r.status_code == 409 and r.json()["error"]["code"] == "mode_mismatch"
    assert c.get("/records").status_code == 200 and c.get("/records/app.js").status_code == 200
    c2 = TestClient(A.create_app(practice=A.PracticeSettings(Path(root), SRC, USER, test_mode=True)))
    assert c2.get("/api/practice/records/status").json()["configured"] is False
    r = c2.post("/api/practice/records/session", json={"mode": "provisional"})
    assert r.status_code == 503 and r.json()["error"]["code"] == "not_configured"


def test_settings_read_the_records_directory_from_the_environment(monkeypatch, tmp_path):
    pytest.importorskip("fastapi")
    from backend import api as A
    monkeypatch.setenv("TEPS_PRACTICE_DOCX_ROOT", str(tmp_path))
    monkeypatch.setenv("TEPS_PRACTICE_SOURCE_ID", SRC)
    monkeypatch.setenv("TEPS_PRACTICE_RECORDS", str(tmp_path / "rec"))
    assert A.PracticeSettings.from_env().records_path == tmp_path / "rec"


# ------------------------------------------------------------------ B19: planned sessions of unattempted questions

def all_ids(ps):
    return [q["question_id"] for q in ps.questions if q["question_id"] in ps._provisional]


def answer(rec, ps, root, sid, qid, right=True):
    oid = ps._provisional[qid] if right else next(o["option_id"] for o in next(
        q for q in ps.questions if q["question_id"] == qid)["options"] if o["option_id"] != ps._provisional[qid])
    return R.record_attempt(rec, ps, sid, qid, oid, "provisional", practice_root=root)


def test_planned_sessions_draw_only_unattempted_questions_without_repeats(staged, tmp_path):
    root, ps, q, cand, wrong = setup(staged)
    rec = tmp_path / "records"
    ids = all_ids(ps)
    assert len(ids) == 2
    assert R.plan_options(rec, ps, "provisional", practice_root=root)["remaining"] == 2
    s1 = R.start_session(rec, ps, "provisional", count=1, practice_root=root)
    assert (s1["planned"], s1["requested"], s1["available"]) == (1, 1, 2)
    p1 = R.session_plan(rec, ps, s1["session_id"], practice_root=root)
    assert R.session_plan(rec, ps, s1["session_id"], practice_root=root)["question_ids"] == p1["question_ids"]
    first = p1["question_ids"][0]
    other = next(i for i in ids if i != first)
    with pytest.raises(R.RecordsError, match="question_not_in_session"):
        answer(rec, ps, root, s1["session_id"], other)
    answer(rec, ps, root, s1["session_id"], first, right=False)
    assert R.session_plan(rec, ps, s1["session_id"], practice_root=root)["answered"] == [first]
    opts = R.plan_options(rec, ps, "provisional", practice_root=root)
    assert (opts["attempted"], opts["remaining"]) == (1, 1)
    # fewer remain than requested: only the remaining one, never an attempted question
    s2 = R.start_session(rec, ps, "provisional", count=5, practice_root=root)
    assert (s2["planned"], s2["requested"], s2["available"]) == (1, 5, 1)
    assert R.session_plan(rec, ps, s2["session_id"], practice_root=root)["question_ids"] == [other]
    answer(rec, ps, root, s2["session_id"], other)
    # all answered once: no new planned session, nothing written
    before = sorted(p.name for p in (rec / SRC).iterdir())
    assert R.plan_options(rec, ps, "provisional", practice_root=root)["remaining"] == 0
    with pytest.raises(R.RecordsError, match="no_unattempted_questions"):
        R.start_session(rec, ps, "provisional", count=1, practice_root=root)
    assert sorted(p.name for p in (rec / SRC).iterdir()) == before
    # the wrong-answer note still offers the first question, and a free session can answer it again
    assert [x["question_id"] for x in R.wrong_note(rec, ps, practice_root=root)["items"]] == [first]
    free = R.start_session(rec, ps, "provisional", practice_root=root)
    answer(rec, ps, root, free["session_id"], first)
    assert R.wrong_note(rec, ps, practice_root=root)["items"] == []
    with pytest.raises(R.RecordsError, match="session_not_planned"):
        R.session_plan(rec, ps, free["session_id"], practice_root=root)
    lst = {s["session_id"]: s for s in R.list_sessions(rec, ps, practice_root=root)["sessions"]}
    assert (lst[s1["session_id"]]["planned"], lst[s1["session_id"]]["planned_answered"]) == (1, 1)
    assert lst[free["session_id"]]["planned"] is None


def test_draw_is_random_over_the_unattempted_pool(staged, tmp_path, monkeypatch):
    root, ps, q, cand, wrong = setup(staged)
    seen = set()
    for i in range(40):
        s = R.start_session(tmp_path / f"r{i}", ps, "provisional", count=1, practice_root=root)
        seen.add(R.session_plan(tmp_path / f"r{i}", ps, s["session_id"], practice_root=root)["question_ids"][0])
    assert seen == set(all_ids(ps))                       # 2 questions, 40 draws: both appear (p fail = 2^-39)
    calls = []

    class Fake:
        def sample(self, pool, k):
            calls.append((list(pool), k))
            return list(reversed(pool))[:k]
    monkeypatch.setattr(R.secrets, "SystemRandom", Fake)
    rec = tmp_path / "rx"
    s = R.start_session(rec, ps, "provisional", count=2, practice_root=root)
    assert calls == [(all_ids(ps), 2)]
    ids = R.session_plan(rec, ps, s["session_id"], practice_root=root)["question_ids"]
    assert ids == list(reversed(all_ids(ps))) and len(set(ids)) == len(ids)


@pytest.mark.parametrize("count", [0, -1, 201, "3", True, 2.0])
def test_count_must_be_a_small_positive_integer(staged, tmp_path, count):
    root, ps, q, cand, wrong = setup(staged)
    with pytest.raises(R.RecordsError, match="count_invalid"):
        R.start_session(tmp_path / "rec", ps, "provisional", count=count, practice_root=root)
    assert not (tmp_path / "rec").exists()


def test_verified_mode_has_nothing_to_draw_without_verified_answers(staged, tmp_path):
    root, ps, q, cand, wrong = setup(staged)
    assert R.plan_options(tmp_path / "rec", ps, "verified", practice_root=root)["remaining"] == 0
    with pytest.raises(R.RecordsError, match="no_unattempted_questions"):
        R.start_session(tmp_path / "rec", ps, "verified", count=1, practice_root=root)


def test_damaged_plan_is_refused(staged, tmp_path):
    root, ps, q, cand, wrong = setup(staged)
    rec = tmp_path / "rec"
    s = R.start_session(rec, ps, "provisional", count=2, practice_root=root)
    p = rec / SRC / f"{s['session_id']}.json"
    doc = json.loads(p.read_text(encoding="utf-8"))
    doc["plan"]["question_ids"].append(doc["plan"]["question_ids"][0])
    p.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(R.RecordsError, match="records_unreadable"):
        R.plan_options(rec, ps, "provisional", practice_root=root)


def test_api_planned_session_flow(staged, tmp_path):
    pytest.importorskip("fastapi")
    pytest.importorskip("multipart")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    from backend import api as A
    root, ps, q, cand, wrong = setup(staged)
    c = TestClient(A.create_app(practice=A.PracticeSettings(Path(root), SRC, USER, test_mode=True,
                                                            records_path=tmp_path / "rec")))
    assert c.get("/api/practice/records/options?mode=provisional").json()["remaining"] == 2
    r = c.post("/api/practice/records/session", json={"mode": "provisional", "count": 10})
    assert r.status_code == 200 and (r.json()["planned"], r.json()["requested"]) == (2, 10)
    sid = r.json()["session_id"]
    plan = c.get(f"/api/practice/records/sessions/{sid}/plan").json()
    assert sorted(plan["question_ids"]) == sorted(all_ids(ps)) and plan["answered"] == []
    for qid in plan["question_ids"]:
        r = c.post("/api/practice/records/attempt", json={"session_id": sid, "question_id": qid,
                                                          "option_id": ps._provisional[qid], "mode": "provisional"})
        assert r.status_code == 200
    r = c.post("/api/practice/records/session", json={"mode": "provisional", "count": 1})
    assert r.status_code == 409 and r.json()["error"]["code"] == "no_unattempted_questions"
    r = c.post("/api/practice/records/session", json={"mode": "provisional", "count": "x"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "count_invalid"
    free = c.post("/api/practice/records/session", json={"mode": "provisional"}).json()["session_id"]
    assert c.get(f"/api/practice/records/sessions/{free}/plan").json()["error"]["code"] == "session_not_planned"


def test_page_starts_planned_sessions_and_keeps_retry_paths():
    html = (FRONT / "practice" / "index.html").read_text(encoding="utf-8")
    assert 'id="startPanel"' in html and 'id="count"' in html and 'id="startDone"' in html
    assert "새 연습 회차를 시작할 수 없습니다" in html and "다시 풀기" in html
    assert '"/api/practice/records/options?mode="' in PJS and 'PARAMS.get("session")' in PJS
    assert 'PARAMS.get("all") !== "1"' in PJS and 'PARAMS.get("q")' in PJS and "/plan" in PJS
    assert "이어서 풀기" in RJS


# ------------------------------------------------------------------ B20: learner-chosen reasons and their statistics

import shutil  # noqa: E402

from backend import ai_analysis as AI  # noqa: E402
from pipeline.docx_workspace import DocxWorkspace  # noqa: E402
from pipeline.s4_staging import verify_answer  # noqa: E402
from tests.test_backend_ai_analysis import item_for, write as write_ai  # noqa: E402


def wrong_attempt(rec, ps, root, q, wrong, mode="provisional", sid=None):
    sid = sid or R.start_session(rec, ps, mode, practice_root=root)["session_id"]
    att = R.record_attempt(rec, ps, sid, q["question_id"], wrong, mode, practice_root=root)["attempt_id"]
    return sid, att


def test_learner_choice_is_stored_apart_from_ai_candidates_and_only_it_counts(staged, tmp_path):
    root, ps, q, cand, wrong = setup(staged)
    ai = write_ai(tmp_path / "ai.json", {q["question_id"]: item_for(ps, q)})   # traps: detail_mismatch on wrong options
    rec = tmp_path / "rec"
    sid, att = wrong_attempt(rec, ps, root, q, wrong)
    opt = R.reason_options(rec, ps, sid, att, ai_path=ai, practice_root=root)
    assert [c["code"] for c in opt["ai_candidates"]] == ["detail_mismatch"] and opt["current"] is None
    assert opt["provisional"] is True and [h["code"] for h in opt["holds"]] == ["unsure", "not_listed"]
    # AI candidates alone: nothing counted, the attempt is "unselected"
    st = R.reason_stats(rec, ps, ai_path=ai, practice_root=root)["bases"]["provisional"]
    assert (st["wrong_attempts"], st["picked"], st["unselected"], st["by_category"]) == (1, 0, 1, {})
    out = R.record_reason(rec, ps, sid, att, "detail_mismatch", ai_path=ai, practice_root=root)
    assert out["current"]["source"] == "learner" and out["current"]["is_hold"] is False
    doc = json.loads((rec / SRC / f"{sid}.json").read_text(encoding="utf-8"))
    r = doc["reasons"][0]
    assert (r["choice"], r["ai_candidates"], r["attempt_id"]) == ("detail_mismatch", ["detail_mismatch"], att)
    st = R.reason_stats(rec, ps, ai_path=ai, practice_root=root)["bases"]
    assert st["provisional"]["picked"] == 1 and st["provisional"]["by_category"] == {"detail_mismatch": 1}
    assert st["provisional"]["by_question_type"]["other"] == {"wrong_attempts": 1, "picked": 1,
                                                             "by_category": {"detail_mismatch": 1}}
    assert st["provisional"]["by_ai_kind"] == {"detail": {"detail_mismatch": 1}}
    assert st["provisional"]["ai"] == {"attempts_with_candidates": 1, "candidate_mentions": {"detail_mismatch": 1}}
    assert st["verified"]["wrong_attempts"] == 0 and st["verified"]["by_category"] == {}


def test_holds_are_counted_apart_and_changes_append(staged, tmp_path):
    root, ps, q, cand, wrong = setup(staged)
    ai = write_ai(tmp_path / "ai.json", {q["question_id"]: item_for(ps, q)})
    rec = tmp_path / "rec"
    sid, att = wrong_attempt(rec, ps, root, q, wrong)
    R.record_reason(rec, ps, sid, att, "unsure", ai_path=ai, practice_root=root)
    st = R.reason_stats(rec, ps, ai_path=ai, practice_root=root)["bases"]["provisional"]
    assert (st["picked"], st["held"], st["unselected"], st["by_category"]) == (0, {"unsure": 1, "not_listed": 0}, 0, {})
    out = R.record_reason(rec, ps, sid, att, "not_listed", ai_path=ai, practice_root=root)
    assert out["history"] == 2
    doc = json.loads((rec / SRC / f"{sid}.json").read_text(encoding="utf-8"))
    assert [x["choice"] for x in doc["reasons"]] == ["unsure", "not_listed"]          # earlier choice kept
    st = R.reason_stats(rec, ps, ai_path=ai, practice_root=root)["bases"]["provisional"]
    assert st["held"] == {"unsure": 0, "not_listed": 1}
    R.record_reason(rec, ps, sid, att, "detail_mismatch", ai_path=ai, practice_root=root)
    st = R.reason_stats(rec, ps, ai_path=ai, practice_root=root)["bases"]["provisional"]
    assert st["picked"] == 1 and st["held"] == {"unsure": 0, "not_listed": 0}


@pytest.mark.parametrize("choice", ["scope_error", "coherence_flow", "made_up", "", "time_pressure"])
def test_only_ai_candidates_or_holds_can_be_chosen(staged, tmp_path, choice):
    root, ps, q, cand, wrong = setup(staged)
    ai = write_ai(tmp_path / "ai.json", {q["question_id"]: item_for(ps, q)})
    rec = tmp_path / "rec"
    sid, att = wrong_attempt(rec, ps, root, q, wrong)
    p = rec / SRC / f"{sid}.json"
    before = p.read_bytes()
    with pytest.raises(R.RecordsError, match="reason_invalid"):
        R.record_reason(rec, ps, sid, att, choice, ai_path=ai, practice_root=root)
    assert p.read_bytes() == before


def test_without_ai_candidates_only_holds_are_offered(staged, tmp_path):
    root, ps, q, cand, wrong = setup(staged)
    rec = tmp_path / "rec"
    sid, att = wrong_attempt(rec, ps, root, q, wrong)
    opt = R.reason_options(rec, ps, sid, att, ai_path=None, practice_root=root)
    assert opt["ai_candidates"] == [] and opt["ai_state"] == "not_configured"
    with pytest.raises(R.RecordsError, match="reason_invalid"):
        R.record_reason(rec, ps, sid, att, "detail_mismatch", ai_path=None, practice_root=root)
    R.record_reason(rec, ps, sid, att, "unsure", ai_path=None, practice_root=root)
    # needs_review items still offer their candidates; a disputed candidate withholds them
    it = item_for(ps, q, status="needs_review", review_reasons=["evidence_insufficient"])
    ai = write_ai(tmp_path / "nr.json", {q["question_id"]: it})
    assert R.reason_options(rec, ps, sid, att, ai_path=ai, practice_root=root)["ai_state"] == "needs_review"
    it = item_for(ps, q, status="needs_review", review_reasons=["candidate_disputed"], agrees_with_candidate=False)
    ai = write_ai(tmp_path / "dp.json", {q["question_id"]: it})
    opt = R.reason_options(rec, ps, sid, att, ai_path=ai, practice_root=root)
    assert opt["ai_candidates"] == [] and opt["ai_state"] == "explanations_withheld"


def test_reasons_only_for_wrong_known_attempts(staged, tmp_path):
    root, ps, q, cand, wrong = setup(staged)
    rec = tmp_path / "rec"
    sid = R.start_session(rec, ps, "provisional", practice_root=root)["session_id"]
    ok = R.record_attempt(rec, ps, sid, q["question_id"], cand, "provisional", practice_root=root)["attempt_id"]
    with pytest.raises(R.RecordsError, match="attempt_not_wrong"):
        R.record_reason(rec, ps, sid, ok, "unsure", practice_root=root)
    with pytest.raises(R.RecordsError, match="attempt_unknown"):
        R.record_reason(rec, ps, sid, "att_0000000000000000", "unsure", practice_root=root)
    with pytest.raises(R.RecordsError, match="session_unknown"):
        R.record_reason(rec, ps, "ses_x", ok, "unsure", practice_root=root)


def test_choice_survives_reload_in_plan_and_session_detail(staged, tmp_path):
    root, ps, q, cand, wrong = setup(staged)
    ai = write_ai(tmp_path / "ai.json", {q["question_id"]: item_for(ps, q)})
    rec = tmp_path / "rec"
    sid = R.start_session(rec, ps, "provisional", count=2, practice_root=root)["session_id"]
    _s, att = wrong_attempt(rec, ps, root, q, wrong, sid=sid)
    R.record_reason(rec, ps, sid, att, "detail_mismatch", ai_path=ai, practice_root=root)
    plan = R.session_plan(rec, ps, sid, practice_root=root)
    last = plan["last_attempts"][q["question_id"]]
    assert (last["attempt_id"], last["chosen_option_id"], last["is_correct"]) == (att, wrong, False)
    assert last["reason"]["choice"] == "detail_mismatch"
    d = R.session_detail(rec, ps, sid, practice_root=root)["attempts"][0]
    assert d["reason"]["label"] == "세부 정보 불일치" and d["reason"]["source"] == "learner"
    assert R.reason_options(rec, ps, sid, att, ai_path=ai, practice_root=root)["current"]["choice"] == "detail_mismatch"


def test_verified_and_provisional_statistics_never_mix(staged, tmp_path):
    root, recs, passages = staged
    ps0 = P.load_practice_set(root, SRC)
    q = ps0.questions[0]
    copy_root = tmp_path / "verified_root"
    shutil.copytree(root, copy_root)
    rec_ = next(r for r in recs if r["record_type"] == "reading_question" and r["item"]["question_id"] == q["question_id"])
    with DocxWorkspace(copy_root, SRC, test_mode=True) as w:
        w.record_decision(verify_answer, rec_, passages[rec_["item"]["passage_id"]], actor=USER)
    ps = P.load_practice_set(copy_root, SRC)
    right = ps._answers[q["question_id"]]
    wrong = next(o["option_id"] for o in q["options"] if o["option_id"] != right)
    ai = write_ai(tmp_path / "ai.json", {q["question_id"]: item_for(ps, q)})
    rec = tmp_path / "rec"
    sid, att = wrong_attempt(rec, ps, copy_root, q, wrong, mode="verified")
    R.record_reason(rec, ps, sid, att, "detail_mismatch", ai_path=ai, practice_root=copy_root)
    q2 = ps.questions[1]
    w2 = next(o["option_id"] for o in q2["options"] if o["option_id"] != ps._provisional[q2["question_id"]])
    sid2, att2 = wrong_attempt(rec, ps, copy_root, q2, w2)
    R.record_reason(rec, ps, sid2, att2, "unsure", ai_path=ai, practice_root=copy_root)
    st = R.reason_stats(rec, ps, ai_path=ai, practice_root=copy_root)["bases"]
    assert st["verified"]["by_category"] == {"detail_mismatch": 1} and st["verified"]["held"]["unsure"] == 0
    assert st["provisional"]["by_category"] == {} and st["provisional"]["held"]["unsure"] == 1


def test_damaged_reason_record_is_refused(staged, tmp_path):
    root, ps, q, cand, wrong = setup(staged)
    rec = tmp_path / "rec"
    sid, att = wrong_attempt(rec, ps, root, q, wrong)
    R.record_reason(rec, ps, sid, att, "unsure", practice_root=root)
    p = rec / SRC / f"{sid}.json"
    doc = json.loads(p.read_text(encoding="utf-8"))
    doc["reasons"][0]["choice"] = "detail_mismatch"            # a category the AI never offered
    p.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(R.RecordsError, match="records_unreadable"):
        R.reason_stats(rec, ps, practice_root=root)


def test_api_reason_flow(staged, tmp_path):
    pytest.importorskip("fastapi")
    pytest.importorskip("multipart")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    from backend import api as A
    root, ps, q, cand, wrong = setup(staged)
    ai = write_ai(tmp_path / "ai.json", {q["question_id"]: item_for(ps, q)})
    c = TestClient(A.create_app(practice=A.PracticeSettings(Path(root), SRC, USER, test_mode=True, ai_path=ai,
                                                            records_path=tmp_path / "rec")))
    sid = c.post("/api/practice/records/session", json={"mode": "provisional"}).json()["session_id"]
    att = c.post("/api/practice/records/attempt", json={"session_id": sid, "question_id": q["question_id"],
                                                        "option_id": wrong, "mode": "provisional"}).json()["attempt_id"]
    opt = c.get(f"/api/practice/records/reason?session_id={sid}&attempt_id={att}").json()
    assert opt["ai_candidates"][0]["source"] == "ai"
    r = c.post("/api/practice/records/reason", json={"session_id": sid, "attempt_id": att, "choice": "scope_error"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "reason_invalid"
    r = c.post("/api/practice/records/reason", json={"session_id": sid, "attempt_id": att,
                                                     "choice": "detail_mismatch"})
    assert r.status_code == 200
    st = c.get("/api/practice/records/stats").json()
    assert st["bases"]["provisional"]["by_category"] == {"detail_mismatch": 1} and st["share_denominator"] == "picked"
    detail = c.get(f"/api/practice/records/sessions/{sid}").json()
    assert detail["attempts"][0]["reason"]["choice"] == "detail_mismatch"


def test_pages_offer_and_show_the_learner_choice():
    assert '"/api/practice/records/reason"' in PJS and "(AI 후보)" in PJS and "보류, 유형 통계에서 제외" in PJS
    assert "last_attempts" in PJS and "새 기록으로 저장" in PJS
    rhtml = (FRONT / "records" / "index.html").read_text(encoding="utf-8")
    assert 'id="stats"' in rhtml and "확정 진단이 아닙니다" in rhtml
    assert '"/api/practice/records/stats"' in RJS and "비율의 분모" in RJS and "통계에 더하지 않음" in RJS
    assert "잠정 채점 기준" in RJS and "내가 고른 오답 이유" in RJS


# ------------------------------------------------------------------ B22: session results and wrong-answer retry

def wrong_of(ps, qid):
    q = next(x for x in ps.questions if x["question_id"] == qid)
    return next(o["option_id"] for o in q["options"] if o["option_id"] != ps._provisional[qid])


def test_result_of_a_partial_planned_session(staged, tmp_path):
    root, ps, q, cand, wrong = setup(staged)
    rec = tmp_path / "rec"
    sid = R.start_session(rec, ps, "provisional", count=2, practice_root=root)["session_id"]
    ids = R.session_plan(rec, ps, sid, practice_root=root)["question_ids"]
    R.record_attempt(rec, ps, sid, ids[0], wrong_of(ps, ids[0]), "provisional", practice_root=root)
    r = R.session_result(rec, ps, sid, practice_root=root)
    assert (r["total"], r["answered"], r["unanswered"]) == (2, 1, 1)
    assert r["results"] == {"verified": {"correct": 0, "wrong": 0}, "provisional": {"correct": 0, "wrong": 1}}
    assert [w["question_id"] for w in r["wrong"]] == [ids[0]] and r["wrong"][0]["reason"] is None
    assert r["reasons"] == {"picked": 0, "held": 0, "unselected": 1} and r["retry_sessions"] == []


def test_latest_attempt_counts_and_reasons_are_shown(staged, tmp_path):
    root, ps, q, cand, wrong = setup(staged)
    ai = write_ai(tmp_path / "ai.json", {q["question_id"]: item_for(ps, q)})
    rec = tmp_path / "rec"
    sid = R.start_session(rec, ps, "provisional", count=2, practice_root=root)["session_id"]
    ids = R.session_plan(rec, ps, sid, practice_root=root)["question_ids"]
    for qid in ids:
        R.record_attempt(rec, ps, sid, qid, wrong_of(ps, qid), "provisional", practice_root=root)
    other = next(i for i in ids if i != q["question_id"])
    R.record_attempt(rec, ps, sid, other, ps._provisional[other], "provisional", practice_root=root)  # fixed later
    att = R.session_plan(rec, ps, sid, practice_root=root)["last_attempts"][q["question_id"]]["attempt_id"]
    R.record_reason(rec, ps, sid, att, "detail_mismatch", ai_path=ai, practice_root=root)
    r = R.session_result(rec, ps, sid, practice_root=root)
    assert (r["total"], r["answered"], r["unanswered"]) == (2, 2, 0)
    assert r["results"]["provisional"] == {"correct": 1, "wrong": 1}
    assert [w["question_id"] for w in r["wrong"]] == [q["question_id"]]
    assert r["wrong"][0]["reason"]["choice"] == "detail_mismatch" and r["reasons"]["picked"] == 1


def test_retry_holds_only_the_wrong_questions_in_order_and_keeps_the_source(staged, tmp_path):
    root, ps, q, cand, wrong = setup(staged)
    ai = write_ai(tmp_path / "ai.json", {q["question_id"]: item_for(ps, q)})
    rec = tmp_path / "rec"
    sid = R.start_session(rec, ps, "provisional", count=2, practice_root=root)["session_id"]
    ids = R.session_plan(rec, ps, sid, practice_root=root)["question_ids"]
    for qid in ids:
        R.record_attempt(rec, ps, sid, qid, wrong_of(ps, qid), "provisional", practice_root=root)
    att = R.session_plan(rec, ps, sid, practice_root=root)["last_attempts"][q["question_id"]]["attempt_id"]
    R.record_reason(rec, ps, sid, att, "detail_mismatch", ai_path=ai, practice_root=root)
    src = rec / SRC / f"{sid}.json"
    before = src.read_bytes()
    out = R.start_retry_session(rec, ps, sid, practice_root=root)
    assert out["planned"] == 2 and out["origin"] == {"kind": "retry_wrong", "session_id": sid}
    plan = R.session_plan(rec, ps, out["session_id"], practice_root=root)
    assert plan["question_ids"] == ids and plan["origin"]["ordinal"] == 1 and plan["last_attempts"] == {}
    # the retry records new attempts; a new miss starts without a reason (nothing copied)
    R.record_attempt(rec, ps, out["session_id"], q["question_id"], wrong, "provisional", practice_root=root)
    new_att = R.session_plan(rec, ps, out["session_id"], practice_root=root)["last_attempts"][q["question_id"]]
    assert new_att["attempt_id"] != att and new_att["reason"] is None
    assert R.reason_options(rec, ps, out["session_id"], new_att["attempt_id"], ai_path=ai,
                            practice_root=root)["current"] is None
    assert src.read_bytes() == before                                      # source session untouched
    r0 = R.session_result(rec, ps, sid, practice_root=root)
    # the plan order is random: find the reasoned question by id, not by position (fixed in B24; failed ~1 in 2 runs)
    mine = [w for w in r0["wrong"] if w["question_id"] == q["question_id"]]
    assert r0["results"]["provisional"]["wrong"] == 2 and len(mine) == 1 and mine[0]["reason"]["choice"] == "detail_mismatch"
    assert [w["question_id"] for w in r0["wrong"]] == ids                  # wrong list keeps the session order
    assert [c["session_id"] for c in r0["retry_sessions"]] == [out["session_id"]]
    r1 = R.session_result(rec, ps, out["session_id"], practice_root=root)
    assert r1["origin"]["ordinal"] == 1 and (r1["total"], r1["answered"], r1["unanswered"]) == (2, 1, 1)
    # the retry session only takes its own questions; random planning still sees both as attempted
    with pytest.raises(R.RecordsError, match="no_unattempted_questions"):
        R.start_session(rec, ps, "provisional", count=1, practice_root=root)
    st = R.reason_stats(rec, ps, ai_path=ai, practice_root=root)["bases"]["provisional"]
    assert st["by_category"] == {"detail_mismatch": 1} and st["unselected"] == 2     # B20 rules unchanged


def test_retry_only_wrong_not_correct_or_unanswered(staged, tmp_path):
    root, ps, q, cand, wrong = setup(staged)
    rec = tmp_path / "rec"
    sid = R.start_session(rec, ps, "provisional", count=2, practice_root=root)["session_id"]
    ids = R.session_plan(rec, ps, sid, practice_root=root)["question_ids"]
    R.record_attempt(rec, ps, sid, ids[1], wrong_of(ps, ids[1]), "provisional", practice_root=root)   # ids[0] unanswered
    out = R.start_retry_session(rec, ps, sid, practice_root=root)
    assert R.session_plan(rec, ps, out["session_id"], practice_root=root)["question_ids"] == [ids[1]]
    # a session with only correct answers: no retry session, nothing written
    s2 = R.start_session(rec, ps, "provisional", practice_root=root)["session_id"]
    R.record_attempt(rec, ps, s2, q["question_id"], cand, "provisional", practice_root=root)
    n = len(list((rec / SRC).iterdir()))
    with pytest.raises(R.RecordsError, match="no_wrong_answers"):
        R.start_retry_session(rec, ps, s2, practice_root=root)
    assert len(list((rec / SRC).iterdir())) == n
    # a wrong answer later fixed in the same session is not wrong any more
    R.record_attempt(rec, ps, s2, ids[1], wrong_of(ps, ids[1]), "provisional", practice_root=root)
    R.record_attempt(rec, ps, s2, ids[1], ps._provisional[ids[1]], "provisional", practice_root=root)
    with pytest.raises(R.RecordsError, match="no_wrong_answers"):
        R.start_retry_session(rec, ps, s2, practice_root=root)
    with pytest.raises(R.RecordsError, match="session_unknown"):
        R.start_retry_session(rec, ps, "ses_20260101T000000_abcdef", practice_root=root)


def test_free_session_result_counts_answered_questions(staged, tmp_path):
    root, ps, q, cand, wrong = setup(staged)
    rec = tmp_path / "rec"
    sid = R.start_session(rec, ps, "provisional", practice_root=root)["session_id"]
    R.record_attempt(rec, ps, sid, q["question_id"], wrong, "provisional", practice_root=root)
    r = R.session_result(rec, ps, sid, practice_root=root)
    assert (r["total"], r["answered"], r["unanswered"]) == (1, 1, 0) and r["session"]["planned"] is None
    out = R.start_retry_session(rec, ps, sid, practice_root=root)
    assert R.session_plan(rec, ps, out["session_id"], practice_root=root)["question_ids"] == [q["question_id"]]


def test_verified_and_provisional_results_stay_apart(staged, tmp_path):
    root, recs, passages = staged
    ps0 = P.load_practice_set(root, SRC)
    q = ps0.questions[0]
    copy_root = tmp_path / "verified_root"
    shutil.copytree(root, copy_root)
    rec_ = next(r for r in recs if r["record_type"] == "reading_question" and r["item"]["question_id"] == q["question_id"])
    with DocxWorkspace(copy_root, SRC, test_mode=True) as w:
        w.record_decision(verify_answer, rec_, passages[rec_["item"]["passage_id"]], actor=USER)
    ps = P.load_practice_set(copy_root, SRC)
    rec = tmp_path / "rec"
    sid = R.start_session(rec, ps, "provisional", count=2, practice_root=copy_root)["session_id"]
    for qq in ps.questions:
        right = ps._answers.get(qq["question_id"]) or ps._provisional[qq["question_id"]]
        bad = next(o["option_id"] for o in qq["options"] if o["option_id"] != right)
        R.record_attempt(rec, ps, sid, qq["question_id"], bad, "provisional", practice_root=copy_root)
    r = R.session_result(rec, ps, sid, practice_root=copy_root)
    assert r["results"] == {"verified": {"correct": 0, "wrong": 1}, "provisional": {"correct": 0, "wrong": 1}}
    assert {w["answer_basis"] for w in r["wrong"]} == {"verified", "docx_marker"}


def test_damaged_origin_is_refused(staged, tmp_path):
    root, ps, q, cand, wrong = setup(staged)
    rec = tmp_path / "rec"
    sid = R.start_session(rec, ps, "provisional", practice_root=root)["session_id"]
    R.record_attempt(rec, ps, sid, q["question_id"], wrong, "provisional", practice_root=root)
    out = R.start_retry_session(rec, ps, sid, practice_root=root)
    p = rec / SRC / f"{out['session_id']}.json"
    doc = json.loads(p.read_text(encoding="utf-8"))
    doc["origin"]["kind"] = "copy"
    p.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(R.RecordsError, match="records_unreadable"):
        R.list_sessions(rec, ps, practice_root=root)


def test_api_result_and_retry(staged, tmp_path):
    pytest.importorskip("fastapi")
    pytest.importorskip("multipart")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    from backend import api as A
    root, ps, q, cand, wrong = setup(staged)
    c = TestClient(A.create_app(practice=A.PracticeSettings(Path(root), SRC, USER, test_mode=True,
                                                            records_path=tmp_path / "rec")))
    sid = c.post("/api/practice/records/session", json={"mode": "provisional"}).json()["session_id"]
    c.post("/api/practice/records/attempt", json={"session_id": sid, "question_id": q["question_id"],
                                                  "option_id": cand, "mode": "provisional"})
    r = c.post("/api/practice/records/retry", json={"session_id": sid})
    assert r.status_code == 409 and r.json()["error"]["code"] == "no_wrong_answers"
    c.post("/api/practice/records/attempt", json={"session_id": sid, "question_id": q["question_id"],
                                                  "option_id": wrong, "mode": "provisional"})
    res = c.get(f"/api/practice/records/sessions/{sid}/result").json()
    assert res["results"]["provisional"] == {"correct": 0, "wrong": 1}
    new = c.post("/api/practice/records/retry", json={"session_id": sid}).json()
    assert c.get(f"/api/practice/records/sessions/{new['session_id']}/plan").json()["origin"]["kind"] == "retry_wrong"
    assert c.get("/api/practice/records/sessions/ses_x/result").status_code == 404


def test_pages_show_result_and_retry():
    rhtml = (FRONT / "records" / "index.html").read_text(encoding="utf-8")
    assert 'id="result"' in rhtml and '"/api/practice/records/retry"' in RJS and "/result" in RJS
    assert "두 기준은 합치지 않습니다" in RJS and "미응답" in RJS and "오답이 없어 재연습 회차를 만들지 않습니다" in RJS
    assert 'id="sessionKind"' in (FRONT / "practice" / "index.html").read_text(encoding="utf-8")
    assert "오답 재연습 회차" in PJS and "plan.origin" in PJS
