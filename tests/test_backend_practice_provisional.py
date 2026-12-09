"""Provisional practice mode (DOCX answer marks, user decision 2026-12-08 19:12): scores unverified questions against
the parser's DOCX-mark candidate, always labelled and counted apart from verified scoring, and never changes any
status, decision log, registry or staging file. The default mode is unchanged. Synthetic DOCX staged into temporary
roots only."""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

import pytest

from backend import practice as P
from pipeline.docx_workspace import DocxWorkspace
from pipeline.s4_staging import verify_answer
from tests.test_backend_practice import SRC, USER, staged, staging_dir  # noqa: F401  (fixture re-export)

FRONT = Path(__file__).resolve().parents[1] / "frontend" / "practice"
LABEL = "DOCX 표시 기준 · 정답 독립 검증 전"


def files(root):
    return sorted((p.relative_to(root).as_posix(), p.stat().st_size, p.stat().st_mtime_ns)
                  for p in root.rglob("*") if p.is_file())


def candidates(recs):
    return {r["item"]["question_id"]: r["item"]["answer"]["option_id"] for r in recs
            if r["record_type"] == "reading_question"}


def verify_first(staged, tmp_path):
    root, recs, passages = staged
    copy = tmp_path / "verified_root"
    shutil.copytree(root, copy)
    q = next(r for r in recs if r["record_type"] == "reading_question")
    with DocxWorkspace(copy, SRC, test_mode=True) as w:
        w.record_decision(verify_answer, q, passages[q["item"]["passage_id"]], actor=USER)
    return copy, q["item"]["question_id"]


def test_default_mode_is_unchanged(staged):
    root, recs, _ = staged
    ps = P.load_practice_set(root, SRC)
    d = ps.to_dict()
    assert "mode" not in d and d["counts"] == {"questions": 2, "passages": 2, "scorable": 0}
    assert all("provisional_scorable" not in q for q in d["questions"])
    for qid, cand in candidates(recs).items():
        r = P.check_answer(ps, qid, cand)
        assert r == {"api": P.API, "status": "ok", "question_id": qid, "option_id": cand, "scored": False,
                     "correct": None, "correct_option_id": None, "answer_status": "review_required"}


def test_provisional_scores_against_the_docx_mark_and_labels_it(staged):
    root, recs, _ = staged
    ps = P.load_practice_set(root, SRC)
    d = ps.to_dict("provisional")
    assert d["mode"] == "provisional" and d["provisional_label"] == LABEL
    assert d["counts"] == {"questions": 2, "passages": 2, "scorable": 0, "provisional_scorable": 2}
    assert '"answer"' not in json.dumps(d) and "correct_option_id" not in json.dumps(d)   # never listed in advance
    review = {r["item"]["question_id"]: r["ingest"]["requires_human_review"] for r in recs
              if r["record_type"] == "reading_question"}
    for q in d["questions"]:
        assert q["provisional_scorable"] is True and q["scorable"] is False
        assert q["requires_human_review"] is review[q["question_id"]]
    assert any(review.values())                                            # the not_belong group asks for review
    for qid, cand in candidates(recs).items():
        q = next(x for x in ps.questions if x["question_id"] == qid)
        wrong = next(o["option_id"] for o in q["options"] if o["option_id"] != cand)
        r = P.check_answer(ps, qid, cand, "provisional")
        assert r["scored"] is True and r["correct"] is True and r["provisional"] is True
        assert r["basis"] == "docx_marker" and r["label"] == LABEL and r["answer_status"] == "review_required"
        assert r["correct_option_id"] == cand
        r = P.check_answer(ps, qid, wrong, "provisional")
        assert r["scored"] is True and r["correct"] is False and r["provisional"] is True


def test_nothing_is_written_in_either_mode(staged):
    root, recs, _ = staged
    before = files(root)
    ps = P.load_practice_set(root, SRC)
    for mode in ("verified", "provisional"):
        ps.to_dict(mode)
        for qid, cand in candidates(recs).items():
            P.check_answer(ps, qid, cand, mode)
    assert files(root) == before
    assert all(q["answer_status"] == "review_required" for q in P.load_practice_set(root, SRC).questions)


def test_verified_scoring_stays_verified_and_separate(staged, tmp_path):
    root, vqid = verify_first(staged, tmp_path)
    ps = P.load_practice_set(root, SRC)
    d = ps.to_dict("provisional")
    assert d["counts"]["scorable"] == 1 and d["counts"]["provisional_scorable"] == 1
    vq = next(q for q in d["questions"] if q["question_id"] == vqid)
    assert vq["scorable"] is True and vq["provisional_scorable"] is False
    right = ps._answers[vqid]
    for mode in ("verified", "provisional"):
        r = P.check_answer(ps, vqid, right, mode)
        assert r["scored"] is True and r["correct"] is True and r["answer_status"] == "verified"
        assert r.get("provisional", False) is False
    assert P.check_answer(ps, vqid, right, "provisional")["basis"] == "verified"
    other = next(q for q in d["questions"] if q["question_id"] != vqid)
    assert P.check_answer(ps, other["question_id"], other["options"][0]["option_id"])["scored"] is False


@pytest.mark.parametrize("damage", ["origin", "source_kind", "option", "state"])
def test_missing_or_invalid_candidate_is_not_scored(staged, damage):
    root, recs, _ = staged
    ps = P.load_practice_set(root, SRC)
    rec = json.loads(json.dumps(next(r for r in recs if r["record_type"] == "reading_question")))
    if damage == "origin":
        rec["item"]["answer"]["origin"] = "ai"
    elif damage == "source_kind":
        rec["ingest"]["answer_source"]["kind"] = "other"
    elif damage == "option":
        rec["item"]["answer"]["option_id"] = "o_not_an_option"
    else:
        rec["ingest"]["answer_state"] = "pending"
    assert P._provisional_candidate(rec) is None
    qid = rec["item"]["question_id"]
    ps._provisional.pop(qid)                                  # what load_practice_set does for such a record
    r = P.check_answer(ps, qid, ps.questions[0]["options"][0]["option_id"] if ps.questions[0]["question_id"] == qid
                       else next(q for q in ps.questions if q["question_id"] == qid)["options"][0]["option_id"],
                       "provisional")
    assert r["scored"] is False and r["provisional"] is False and r["basis"] is None
    assert ps.to_dict("provisional")["counts"]["provisional_scorable"] == 1


def test_unknown_mode_is_refused(staged):
    root, recs, _ = staged
    ps = P.load_practice_set(root, SRC)
    with pytest.raises(P.PracticeError, match="mode_invalid"):
        ps.to_dict("everything")
    qid, cand = next(iter(candidates(recs).items()))
    with pytest.raises(P.PracticeError, match="mode_invalid"):
        P.check_answer(ps, qid, cand, "verified_or_marked")


# ------------------------------------------------------------------ page

JS = (FRONT / "app.js").read_text(encoding="utf-8")
HTML = (FRONT / "index.html").read_text(encoding="utf-8")


def test_page_labels_provisional_mode_and_counts_it_apart():
    # B25: a short "잠정 정답" mark everywhere; the full label is explained once, in the collapsible #provHelp box
    assert 'id="provHelp"' in HTML and LABEL in HTML[HTML.index('id="provHelp"'):HTML.index("</details>")]
    assert HTML.count(LABEL) == 1 and LABEL not in JS
    assert 'const PROV_SHORT = "잠정 정답"' in JS and 'id="provTag"' in HTML and ">잠정 정답<" in HTML
    assert 'get("mode") === "provisional"' in JS and "mode: MODE" in JS
    assert "r.scored && !r.provisional" in JS and "r.scored && r.provisional" in JS
    assert "잠정 정답과 같습니다." in JS and "잠정 정답과 다릅니다." in JS and 'href="/practice?mode=provisional"' in HTML
    assert "검토가 필요한 문항" in HTML
    for forbidden in ("localStorage", "sessionStorage", "innerHTML", "eval("):
        assert forbidden not in JS


# ------------------------------------------------------------------ HTTP API

def test_api_modes(staged):
    pytest.importorskip("fastapi")
    pytest.importorskip("multipart")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    from backend import api as A
    root, recs, _ = staged
    c = TestClient(A.create_app(practice=A.PracticeSettings(Path(root), SRC, USER, test_mode=True)))
    assert "mode" not in c.get("/api/practice/questions").json()
    b = c.get("/api/practice/questions?mode=provisional").json()
    assert b["mode"] == "provisional" and b["counts"]["provisional_scorable"] == 2
    assert c.get("/api/practice/questions?mode=x").status_code == 422
    qid, cand = next(iter(candidates(recs).items()))
    r = c.post("/api/practice/check", json={"question_id": qid, "option_id": cand}).json()
    assert r["scored"] is False and "provisional" not in r
    r = c.post("/api/practice/check", json={"question_id": qid, "option_id": cand, "mode": "provisional"}).json()
    assert r["scored"] is True and r["provisional"] is True and r["basis"] == "docx_marker"
    assert c.post("/api/practice/check", json={"question_id": qid, "option_id": cand, "mode": 3}).status_code == 422
    assert c.post("/api/practice/check", json={"question_id": qid, "option_id": cand, "mode": "x"}).status_code == 422


def test_launcher_accepts_the_provisional_option(monkeypatch):
    from tools import start_docx_preview as L
    # isolate from the machine: no real port check, no real browser (fails the test if anything tries to open one)
    monkeypatch.setattr(L, "port_in_use", lambda *a, **k: False)
    monkeypatch.setattr(L.webbrowser, "open", lambda *a, **k: (_ for _ in ()).throw(AssertionError("browser opened")))
    monkeypatch.setattr(L, "problems", lambda s: ["blocked for the test"])
    assert L.main(["--provisional"]) == 1
    assert L.PROVISIONAL_URL == "http://127.0.0.1:8000/practice?mode=provisional"
