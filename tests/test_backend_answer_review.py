"""Answer review (backend/answer_review.py, the /review page and its API): one explicit user verification at a time
through the existing Registry v2 procedure; the practice page then scores only verified answers. Synthetic DOCX staged
into a temporary root (DocxWorkspace test_mode=True)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

import pipeline.docx_workspace as dw
from backend import answer_review as R
from backend import practice as P
from pipeline.docx_decisions import read_docx_log
from pipeline.docx_workspace import DocxWorkspace
from tests.test_backend_practice import SRC, USER, staged, staging_dir  # noqa: F401  (fixture re-export)

FRONT = Path(__file__).resolve().parents[1] / "frontend" / "review"


def log_lines(root):
    return read_docx_log(root / "ingest" / "review" / SRC / "decisions.jsonl")


def files(root):
    return sorted((p.relative_to(root).as_posix(), p.stat().st_size, p.stat().st_mtime_ns)
                  for p in root.rglob("*") if p.is_file())


def first_candidate(root):
    it = next(i for i in R.review_items(root, SRC)["items"] if i["candidate"])
    return it["question_id"], it["candidate"]["option_id"]


def do_verify(root, qid, oid, **kw):
    return R.verify(root, SRC, qid, oid, confirm=kw.pop("confirm", True), actor=USER, test_mode=True, **kw)


# ------------------------------------------------------------------ listing (read-only)

def test_listing_shows_unverified_candidates_and_writes_nothing(staged):
    root, recs, _ = staged
    before = files(root)
    body = R.review_items(root, SRC)
    assert body["counts"] == {"questions": 2, "verified": 0, "review_required": 2}
    by_id = {r["item"]["question_id"]: r for r in recs if r["record_type"] == "reading_question"}
    for it in body["items"]:
        c = it["candidate"]
        assert c["verified"] is False and c["origin"] == "answer_key" and c["source_kind"] == "docx_marker"
        assert c["option_id"] == by_id[it["question_id"]]["item"]["answer"]["option_id"]
    assert files(root) == before


# ------------------------------------------------------------------ verification

def test_explicit_verification_writes_one_answer_verified_line_and_practice_scores_it(staged):
    root, _, _ = staged
    qid, oid = first_candidate(root)
    n0 = len(log_lines(root))
    out = do_verify(root, qid, oid)
    assert out["answer_status"] == "verified"
    lines = log_lines(root)
    assert len(lines) == n0 + 1 and lines[-1]["decision"] == "answer_verified" and lines[-1]["id"] == out["decision_id"]
    assert lines[-1]["actor"] == USER
    items = {i["question_id"]: i for i in R.review_items(root, SRC)["items"]}
    assert items[qid]["answer_status"] == "verified" and items[qid]["candidate"] is None
    P._CACHE.clear()
    ps = P.cached_practice_set(root, SRC)
    assert ps.to_dict()["counts"]["scorable"] == 1
    r = P.check_answer(ps, qid, oid)
    assert r["scored"] is True and r["correct"] is True
    other = next(q for q in ps.questions if q["question_id"] != qid)
    assert P.check_answer(ps, other["question_id"], other["options"][0]["option_id"])["scored"] is False
    with DocxWorkspace(root, SRC, test_mode=True):            # the workspace still opens cleanly (checkpoint, chain)
        pass


def test_staging_records_are_never_rewritten(staged):
    root, _, _ = staged
    before = {p.name: p.read_bytes() for p in staging_dir(root).iterdir()}
    qid, oid = first_candidate(root)
    do_verify(root, qid, oid)
    assert {p.name: p.read_bytes() for p in staging_dir(root).iterdir()} == before


@pytest.mark.parametrize("confirm", [False, None, "yes", 1])
def test_without_explicit_confirmation_nothing_is_written(staged, confirm):
    root, _, _ = staged
    before = files(root)
    qid, oid = first_candidate(root)
    with pytest.raises(R.ReviewError, match="not_confirmed"):
        do_verify(root, qid, oid, confirm=confirm)
    assert files(root) == before


def test_second_verification_is_refused(staged):
    root, _, _ = staged
    qid, oid = first_candidate(root)
    do_verify(root, qid, oid)
    n = len(log_lines(root))
    with pytest.raises(R.ReviewError, match="already_verified"):
        do_verify(root, qid, oid)
    assert len(log_lines(root)) == n


def test_unknown_question_or_changed_candidate_is_refused(staged):
    root, recs, _ = staged
    before = files(root)
    qid, oid = first_candidate(root)
    with pytest.raises(R.ReviewError, match="question_unknown"):
        do_verify(root, "q_unknown", oid)
    other = next(o["option_id"] for r in recs if r["record_type"] == "reading_question"
                 and r["item"]["question_id"] == qid for o in r["item"]["options"] if o["option_id"] != oid)
    with pytest.raises(R.ReviewError, match="candidate_changed"):
        do_verify(root, qid, other)
    with pytest.raises(R.ReviewError, match="request_invalid"):
        do_verify(root, None, oid)
    assert files(root) == before


def test_registry_write_failure_is_reported_and_the_log_stays_consistent(staged, monkeypatch):
    root, _, _ = staged
    qid, oid = first_candidate(root)
    n = len(log_lines(root))

    def boom(point):
        if point == "after_backup":
            raise OSError("disk full (simulated)")
    monkeypatch.setattr(dw, "_FAULT_HOOK", boom)
    with pytest.raises(R.ReviewError, match="registry_write_failed"):
        do_verify(root, qid, oid)
    monkeypatch.setattr(dw, "_FAULT_HOOK", None)
    assert len(log_lines(root)) == n
    P._CACHE.clear()
    assert P.cached_practice_set(root, SRC).to_dict()["counts"]["scorable"] == 0


def test_busy_workspace_is_refused(staged):
    root, _, _ = staged
    qid, oid = first_candidate(root)
    with DocxWorkspace(root, SRC, test_mode=True):
        with pytest.raises(R.ReviewError, match="workspace_busy"):
            do_verify(root, qid, oid)


def test_real_root_without_guard_configuration_is_refused(staged, monkeypatch):
    root, _, _ = staged
    monkeypatch.delenv("TEPS_DOCX_DATA_DIR", raising=False)
    qid, oid = first_candidate(root)
    before = files(root)
    with pytest.raises(R.ReviewError, match="workspace_refused"):
        R.verify(root, SRC, qid, oid, confirm=True, actor=USER)              # test_mode False: WS-2a applies
    assert files(root) == before


def test_bad_actor_is_refused(staged):
    root, _, _ = staged
    qid, oid = first_candidate(root)
    with pytest.raises(R.ReviewError):
        R.verify(root, SRC, qid, oid, confirm=True, actor="pipeline", test_mode=True)


# ------------------------------------------------------------------ page (static checks)

HTML = (FRONT / "index.html").read_text(encoding="utf-8")
JS = (FRONT / "app.js").read_text(encoding="utf-8")


def test_page_loads_only_its_own_script_and_stores_nothing():
    assert re.findall(r"<script[^>]*>", HTML) == ['<script src="/review/app.js">']
    for text in (HTML, JS):
        assert "http://" not in text and "https://" not in text and "//cdn" not in text
    for forbidden in ("localStorage", "sessionStorage", "indexedDB", "document.cookie", "innerHTML", "outerHTML",
                      "insertAdjacentHTML", "document.write", "eval(", "new Function"):
        assert forbidden not in JS, forbidden


def test_page_writes_only_after_the_confirmation_click_and_one_question_at_a_time():
    assert JS.count("fetch(") == 2
    assert JS.count('fetch("/api/review/verify"') == 1
    body = JS[JS.index("async function confirmYes"):JS.index("function move")]
    assert 'fetch("/api/review/verify"' in body and "confirm: true" in body
    assert "confirmYes" in JS and 'addEventListener("click", confirmYes)' in JS
    assert "미검증" in JS and "취소" in HTML
    assert not re.search(r"(?i)verify.?all|approve.?all|모두 승인|일괄", JS + HTML)


# ------------------------------------------------------------------ HTTP API

def _client(root):
    pytest.importorskip("fastapi")
    pytest.importorskip("multipart")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    from backend import api as A
    return TestClient(A.create_app(practice=A.PracticeSettings(Path(root), SRC, USER, test_mode=True))), A


def test_api_review_flow_and_errors(staged):
    root, _, _ = staged
    c, A = _client(root)
    assert c.get("/review").status_code == 200 and c.get("/review/app.js").status_code == 200
    body = c.get("/api/review/questions").json()
    assert body["status"] == "ok" and body["counts"]["review_required"] == 2
    it = body["items"][0]
    qid, oid = it["question_id"], it["candidate"]["option_id"]
    assert c.post("/api/review/verify", json={"question_id": qid, "option_id": oid}).status_code == 422
    assert c.post("/api/review/verify", json={"question_id": qid, "option_id": oid, "confirm": False}).status_code == 422
    assert c.post("/api/review/verify", content=b"nope").status_code == 422
    r = c.post("/api/review/verify", json={"question_id": qid, "option_id": oid, "confirm": True})
    assert r.status_code == 200 and r.json()["answer_status"] == "verified"
    r = c.post("/api/review/verify", json={"question_id": qid, "option_id": oid, "confirm": True})
    assert r.status_code == 409 and r.json()["error"]["code"] == "already_verified"
    assert c.post("/api/review/verify", json={"question_id": "q_x", "option_id": oid, "confirm": True}).status_code == 422
    P._CACHE.clear()
    q = next(x for x in c.get("/api/practice/questions").json()["questions"] if x["question_id"] == qid)
    assert q["scorable"] is True
    r = c.post("/api/practice/check", json={"question_id": qid, "option_id": oid}).json()
    assert r["scored"] is True and r["correct"] is True
