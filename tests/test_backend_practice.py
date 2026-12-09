"""Practice slice (backend/practice.py, the /practice page and its API): staged questions in document order, one
choice at a time, scored only for verified answers. Synthetic DOCX staged into a temporary root with the existing
Registry v2 flow (DocxWorkspace test_mode=True)."""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

import pytest

import pipeline.docx_workspace as dw
from backend import practice as P
from pipeline.docx_candidates import build_staging_records, run_document
from pipeline.docx_workspace import DocxWorkspace
from pipeline.s4_staging import verify_answer
from tests.test_docx_candidates import _s3

SRC = "src_docx_synthetic"
USER = "user:tester"
FRONT = Path(__file__).resolve().parents[1] / "frontend" / "practice"


@pytest.fixture
def staged(tmp_path, monkeypatch):
    """A temporary DOCX root with the staging records of the synthetic document (2 normal groups, 2 drafts)."""
    monkeypatch.delenv("TEPS_DATA_DIR", raising=False)
    monkeypatch.setattr(dw, "_git_config", lambda key: None)
    P._CACHE.clear()
    root = tmp_path / "docx_root"
    root.mkdir()
    (tmp_path / "src").mkdir()
    pd, nd = _s3(tmp_path / "src")
    with DocxWorkspace(root, SRC, test_mode=True) as w:
        w.confirm_plan(w.compute_plan(run_document(pd, nd.groups)), actor=USER)
        recs = build_staging_records(nd.groups, w.registry, 1)
        passages = {}
        for r in recs:
            if r["record_type"] == "reading_passage":
                passages[r["item"]["passage_id"]] = r["item"]
                w.write_staging_record(r, 1)
            else:
                w.write_staging_record(r, 1, passages[r["item"]["passage_id"]])
    return root, recs, passages


def staging_dir(root):
    return root / "ingest" / "staging" / SRC / "1"


def with_verified_answer(staged, tmp_path):
    """A copy of the root in which the first question's answer was verified by the user through the existing
    Registry v2 procedure (DocxWorkspace.record_decision with verify_answer -> answer_verified log line)."""
    root, recs, passages = staged
    copy = tmp_path / "verified_root"
    shutil.copytree(root, copy)
    q = next(r for r in recs if r["record_type"] == "reading_question")
    with DocxWorkspace(copy, SRC, test_mode=True) as w:
        v, line = w.record_decision(verify_answer, q, passages[q["item"]["passage_id"]], actor=USER)
    assert line["decision"] == "answer_verified" and v["item"]["answer"]["status"] == "verified"
    return copy, v


# ------------------------------------------------------------------ service

def test_questions_in_document_order_with_passage_stem_and_options(staged):
    root, recs, _ = staged
    ps = P.load_practice_set(root, SRC)
    assert ps.doc_seq == 1 and ps.passages == 2 and len(ps.questions) == 2
    assert [(q["number"], q["group_ordinal"], q["question_ordinal"]) for q in ps.questions] == [(1, 1, 1), (2, 4, 1)]
    by_id = {r["item"]["question_id"]: r["item"] for r in recs if r["record_type"] == "reading_question"}
    for v in ps.questions:
        item = by_id[v["question_id"]]
        assert v["stem"] == item["stem"] and v["passage"]["passage_id"] == item["passage_id"]
        assert [o["option_id"] for o in v["options"]] == [o["option_id"] for o in item["options"]]
        assert set(v) == {"number", "question_id", "group_ordinal", "question_ordinal", "question_type", "passage",
                          "stem", "options", "answer_status", "scorable"}


def test_unverified_answers_are_never_sent_or_scored(staged):
    root, recs, _ = staged
    ps = P.load_practice_set(root, SRC)
    assert all(q["answer_status"] == "review_required" and q["scorable"] is False for q in ps.questions)
    assert ps.to_dict()["counts"] == {"questions": 2, "passages": 2, "scorable": 0}
    dumped = json.dumps(ps.to_dict())
    assert '"answer"' not in dumped and "answer_key" not in dumped and "docx_marker" not in dumped
    q = ps.questions[0]
    for o in q["options"]:
        r = P.check_answer(ps, q["question_id"], o["option_id"])
        assert r["scored"] is False and r["correct"] is None and r["correct_option_id"] is None


def test_verified_answer_is_scored(staged, tmp_path):
    root, v = with_verified_answer(staged, tmp_path)
    ps = P.load_practice_set(root, SRC)
    q = next(x for x in ps.questions if x["question_id"] == v["item"]["question_id"])
    assert q["scorable"] is True and q["answer_status"] == "verified"
    assert ps.to_dict()["counts"]["scorable"] == 1
    right = v["item"]["answer"]["option_id"]
    wrong = next(o["option_id"] for o in q["options"] if o["option_id"] != right)
    r = P.check_answer(ps, q["question_id"], right)
    assert r["scored"] is True and r["correct"] is True and r["correct_option_id"] == right
    r = P.check_answer(ps, q["question_id"], wrong)
    assert r["scored"] is True and r["correct"] is False and r["correct_option_id"] == right
    other = next(x for x in ps.questions if x["question_id"] != q["question_id"])
    assert P.check_answer(ps, other["question_id"], other["options"][0]["option_id"])["scored"] is False


def test_a_hand_edited_verified_staging_file_is_not_scored(staged):
    """Only the decision log can verify an answer: a staging file edited to say 'verified' is reset by carry-over."""
    root, recs, passages = staged
    q = next(r for r in recs if r["record_type"] == "reading_question")
    forged, _line = verify_answer(q, passages[q["item"]["passage_id"]], actor=USER)    # never logged
    path = staging_dir(root) / f"{q['item']['question_id']}.json"
    path.chmod(0o644)
    path.write_text(json.dumps(forged), encoding="utf-8")
    ps = P.load_practice_set(root, SRC)
    assert ps.to_dict()["counts"]["scorable"] == 0
    assert all(x["answer_status"] == "review_required" for x in ps.questions)


def test_damaged_decision_log_refuses_the_set(staged, tmp_path):
    root, _v = with_verified_answer(staged, tmp_path)
    log = root / "ingest" / "review" / SRC / "decisions.jsonl"
    raw = log.read_bytes()
    log.write_bytes(raw[:-20] + b"\n")
    with pytest.raises(P.PracticeError, match="decision_log_invalid"):
        P.load_practice_set(root, SRC)


def test_unknown_question_or_option(staged):
    root, _, _ = staged
    ps = P.load_practice_set(root, SRC)
    with pytest.raises(P.PracticeError, match="question_unknown"):
        P.check_answer(ps, "q_none", "o_none")
    with pytest.raises(P.PracticeError, match="option_unknown"):
        P.check_answer(ps, ps.questions[0]["question_id"], ps.questions[1]["options"][0]["option_id"])


def test_missing_bad_or_damaged_staging_is_refused(staged, tmp_path):
    root, _, _ = staged
    with pytest.raises(P.PracticeError, match="source_id_invalid"):
        P.load_practice_set(root, "BAD")
    with pytest.raises(P.PracticeError, match="no_staging"):
        P.load_practice_set(root, "src_docx_other")
    with pytest.raises(P.PracticeError, match="no_staging"):
        P.load_practice_set(root, SRC, doc_seq=2)
    f = sorted(staging_dir(root).glob("*.json"))[0]
    f.chmod(0o644)
    f.write_text("{not json", encoding="utf-8")
    with pytest.raises(P.PracticeError, match="record_unreadable"):
        P.load_practice_set(root, SRC)


def test_cache_rereads_changed_records(staged, tmp_path):
    root, _, _ = staged
    a = P.cached_practice_set(root, SRC)
    assert P.cached_practice_set(root, SRC) is a
    f = sorted(staging_dir(root).glob("*.json"))[0]
    f.chmod(0o644)
    f.write_text("{not json", encoding="utf-8")
    with pytest.raises(P.PracticeError, match="record_unreadable"):
        P.cached_practice_set(root, SRC)


def test_nothing_is_written(staged):
    root, _, _ = staged
    before = sorted((p.relative_to(root).as_posix(), p.stat().st_mtime_ns) for p in root.rglob("*") if p.is_file())
    ps = P.load_practice_set(root, SRC)
    P.check_answer(ps, ps.questions[0]["question_id"], ps.questions[0]["options"][0]["option_id"])
    assert sorted((p.relative_to(root).as_posix(), p.stat().st_mtime_ns)
                  for p in root.rglob("*") if p.is_file()) == before


# ------------------------------------------------------------------ page (static checks, standard library)

HTML = (FRONT / "index.html").read_text(encoding="utf-8")
JS = (FRONT / "app.js").read_text(encoding="utf-8")


def test_page_loads_only_its_own_script():
    assert re.findall(r"<script[^>]*>", HTML) == ['<script src="/practice/app.js">']
    for text in (HTML, JS):
        assert "http://" not in text and "https://" not in text and "//cdn" not in text
    assert "<link" not in HTML and "@import" not in HTML


def test_script_stores_nothing_and_writes_text_only():
    for forbidden in ("localStorage", "sessionStorage", "indexedDB", "document.cookie", "caches.",
                      "innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"):
        assert forbidden not in JS, forbidden
    assert JS.count("fetch(") == 9
    assert 'fetch("/api/practice/questions?mode=" + MODE, { cache: "no-store" })' in JS
    assert 'fetch("/api/practice/check", {' in JS and 'cache: "no-store"' in JS


def test_script_shows_unscored_state_and_uses_only_api_fields():
    assert "채점하지 않습니다" in JS and "채점하지 않습니다" in HTML
    for name in ("question_id", "option_id", "scorable", "scored", "correct", "correct_option_id", "passage",
                 "stem", "options", "label", "text"):
        assert name in JS
    assert "answer_status" not in JS or "scorable" in JS


# ------------------------------------------------------------------ HTTP API (needs the backend dependencies)

def _client(root, source=SRC):
    pytest.importorskip("fastapi")
    pytest.importorskip("multipart")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    from backend import api as A
    return TestClient(A.create_app(practice=A.PracticeSettings(Path(root), source))), A


def test_api_page_questions_and_check(staged):
    root, _, _ = staged
    c, A = _client(root)
    page = c.get("/practice")
    assert page.status_code == 200 and "default-src 'none'" in page.headers["content-security-policy"]
    assert page.headers["cache-control"] == "no-store"
    assert c.get("/practice/app.js").status_code == 200
    r = c.get("/api/practice/questions")
    body = r.json()
    assert r.status_code == 200 and body["status"] == "ok" and body["counts"]["questions"] == 2
    assert r.headers["cache-control"] == "no-store"
    q = body["questions"][0]
    r = c.post("/api/practice/check", json={"question_id": q["question_id"], "option_id": q["options"][0]["option_id"]})
    assert r.status_code == 200 and r.json()["scored"] is False and r.json()["correct_option_id"] is None


def test_api_errors(staged, monkeypatch):
    root, _, _ = staged
    c, A = _client(root)
    q = c.get("/api/practice/questions").json()["questions"][0]
    assert c.post("/api/practice/check", json={"question_id": q["question_id"], "option_id": "o_x"}).status_code == 422
    assert c.post("/api/practice/check", json={"question_id": 1}).status_code == 422
    assert c.post("/api/practice/check", content=b"not json").status_code == 422
    c2, _ = _client(root, "src_docx_other")
    assert c2.get("/api/practice/questions").status_code == 404
    monkeypatch.delenv(A.ENV_PRACTICE_ROOT, raising=False)
    monkeypatch.delenv(A.ENV_PRACTICE_SOURCE, raising=False)
    from fastapi.testclient import TestClient
    r = TestClient(A.create_app()).get("/api/practice/questions")
    assert r.status_code == 503 and r.json()["error"]["code"] == "settings_missing"


def test_api_settings_from_environment(staged, monkeypatch):
    root, _, _ = staged
    c, A = _client(root)
    monkeypatch.setenv(A.ENV_PRACTICE_ROOT, str(root))
    monkeypatch.setenv(A.ENV_PRACTICE_SOURCE, SRC)
    from fastapi.testclient import TestClient
    assert TestClient(A.create_app()).get("/api/practice/questions").json()["counts"]["questions"] == 2


# ------------------------------------------------------------------ launcher

def test_launcher_accepts_the_practice_option(monkeypatch, capsys):
    from tools import start_docx_preview as L
    # isolate from the machine: no real port check, no real browser (fails the test if anything tries to open one)
    monkeypatch.setattr(L, "port_in_use", lambda *a, **k: False)
    monkeypatch.setattr(L.webbrowser, "open", lambda *a, **k: (_ for _ in ()).throw(AssertionError("browser opened")))
    monkeypatch.setattr(L, "problems", lambda s: ["blocked for the test"])
    assert L.main(["--practice"]) == 1                                # argument accepted, then the checks stop it
    assert L.main(["--practice", "--no-browser"]) == 2
    assert L.PRACTICE_URL == "http://127.0.0.1:8000/practice"
