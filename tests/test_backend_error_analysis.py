"""Wrong-answer analysis, first slice (backend/error_analysis.py, PRD FR-30, AI_DESIGN.md §4): chosen option vs. the
answer candidate with its basis, the A2-taxonomy categories plausible for the question type (never assigned), and an
explicit "explanation source missing" state (no reasons are invented). Synthetic DOCX in temporary roots only."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from backend import error_analysis as E
from backend import practice as P
from pipeline.docx_workspace import DocxWorkspace
from pipeline.s4_staging import verify_answer
from tests.test_backend_practice import SRC, USER, staged, staging_dir  # noqa: F401  (fixture re-export)

FRONT = Path(__file__).resolve().parents[1] / "frontend" / "practice"


def files(root):
    return sorted((p.relative_to(root).as_posix(), p.stat().st_size, p.stat().st_mtime_ns)
                  for p in root.rglob("*") if p.is_file())


def wrong_choice(ps, qid, right):
    q = next(x for x in ps.questions if x["question_id"] == qid)
    return next(o["option_id"] for o in q["options"] if o["option_id"] != right)


def questions(recs):
    return [r for r in recs if r["record_type"] == "reading_question"]


# ------------------------------------------------------------------ taxonomy (AI_DESIGN.md §4)

def test_taxonomy_is_the_fixed_a2_enum():
    assert list(E.TAXONOMY) == ["vocabulary_gap", "syntax_parsing", "connector_logic", "detail_mismatch",
                                "inference_overreach", "scope_error", "distractor_word_match", "negation_missed",
                                "coherence_flow", "time_pressure"]


@pytest.mark.parametrize("qtype,polarity,present,absent", [
    ("irrelevant_sentence", None, {"coherence_flow"}, {"connector_logic", "negation_missed", "time_pressure"}),
    ("other", None, set(), {"coherence_flow", "connector_logic", "negation_missed", "time_pressure"}),
    ("blank_connector", None, {"connector_logic"}, {"coherence_flow"}),
    ("detail", "negative", {"negation_missed"}, {"coherence_flow", "connector_logic"}),
])
def test_plausibility_rules(qtype, polarity, present, absent):
    cats, excluded = E.plausible_categories(qtype, polarity)
    assert present <= set(cats) and not (absent & set(cats)) and absent <= set(excluded)
    assert "time_pressure" in excluded and excluded["time_pressure"] == "no_time_data"
    assert {"vocabulary_gap", "detail_mismatch", "inference_overreach"} <= set(cats)


# ------------------------------------------------------------------ provisional (DOCX mark) analysis

def test_provisional_wrong_answer_analysis(staged):
    root, recs, _ = staged
    ps = P.load_practice_set(root, SRC)
    for r in questions(recs):
        qid, cand = r["item"]["question_id"], r["item"]["answer"]["option_id"]
        wrong = wrong_choice(ps, qid, cand)
        a = E.analyse(ps, qid, wrong, "provisional")
        assert a["chosen"]["option_id"] == wrong and a["answer_candidate"]["option_id"] == cand
        assert a["answer_candidate"]["provisional"] is True and a["answer_candidate"]["basis"] == "docx_marker"
        assert a["answer_candidate"]["label_text"] == P.PROVISIONAL_LABEL
        assert a["reasons"] == {"state": "explanation_source_missing", "chosen_is_wrong_because": None,
                                "candidate_is_right_because": None,
                                "missing": ["key_reason_with_quote", "chosen_option_reason_with_quote"]}
        assert a["note"] == {"state": "not_configured", "problem": None}
        assert a["error_categories"]["state"] == "candidates_not_assigned"
        assert a["evidence"]["sufficient"] is False and a["evidence"]["needs_review"] is True
        assert "answer_not_independently_verified" in a["evidence"]["reasons"]
        assert a["requires_human_review"] is bool(r["ingest"]["requires_human_review"])
        codes = {c["code"] for c in a["error_categories"]["plausible"]}
        assert ("coherence_flow" in codes) is (r["item"]["question_type"] == "irrelevant_sentence")


def test_no_analysis_for_unscored_or_correct_choices(staged):
    root, recs, _ = staged
    ps = P.load_practice_set(root, SRC)
    r = questions(recs)[0]
    qid, cand = r["item"]["question_id"], r["item"]["answer"]["option_id"]
    with pytest.raises(P.PracticeError, match="not_scored"):
        E.analyse(ps, qid, wrong_choice(ps, qid, cand))              # default mode: unverified is never scored
    with pytest.raises(P.PracticeError, match="not_wrong"):
        E.analyse(ps, qid, cand, "provisional")
    with pytest.raises(P.PracticeError, match="option_unknown"):
        E.analyse(ps, qid, "o_unknown", "provisional")


# ------------------------------------------------------------------ verified analysis

def test_verified_wrong_answer_analysis_is_labelled_verified(staged, tmp_path):
    root, recs, passages = staged
    copy = tmp_path / "verified_root"
    shutil.copytree(root, copy)
    r = questions(recs)[0]
    with DocxWorkspace(copy, SRC, test_mode=True) as w:
        w.record_decision(verify_answer, r, passages[r["item"]["passage_id"]], actor=USER)
    ps = P.load_practice_set(copy, SRC)
    qid, right = r["item"]["question_id"], r["item"]["answer"]["option_id"]
    for mode in ("verified", "provisional"):
        a = E.analyse(ps, qid, wrong_choice(ps, qid, right), mode)
        assert a["answer_candidate"]["basis"] == "verified" and a["answer_candidate"]["provisional"] is False
        assert a["answer_candidate"]["label_text"] == "검증된 정답"
        assert "answer_not_independently_verified" not in a["evidence"]["reasons"]
        assert a["reasons"]["state"] == "explanation_source_missing"


def test_analysis_writes_nothing(staged):
    root, recs, _ = staged
    before = files(root)
    ps = P.load_practice_set(root, SRC)
    for r in questions(recs):
        qid, cand = r["item"]["question_id"], r["item"]["answer"]["option_id"]
        E.analyse(ps, qid, wrong_choice(ps, qid, cand), "provisional")
    assert files(root) == before


# ------------------------------------------------------------------ page

JS = (FRONT / "app.js").read_text(encoding="utf-8")
HTML = (FRONT / "index.html").read_text(encoding="utf-8")


def test_page_shows_the_analysis_without_inventing_reasons():
    assert 'id="analyse"' in HTML and 'id="analysis"' in HTML
    assert '"/api/practice/analysis"' in JS and "mode: MODE" in JS
    assert "설명 근거 추가 필요" in JS and "배정된 오류 유형 없음" in JS and "추가 검토 필요" in JS
    assert 'prov ? `${PROV_SHORT}: ` : "정답: "' in JS and '"badge ok", "검증된 정답"' in JS   # B25: short labels
    for forbidden in ("localStorage", "sessionStorage", "innerHTML", "eval("):
        assert forbidden not in JS
    for code in ("explanation_source_missing", "ai_analysis_not_enabled", "category_not_assigned",
                 "answer_not_independently_verified", "parser_requested_human_review"):
        assert code in JS


# ------------------------------------------------------------------ HTTP API

def test_api_analysis(staged):
    pytest.importorskip("fastapi")
    pytest.importorskip("multipart")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    from backend import api as A
    root, recs, _ = staged
    c = TestClient(A.create_app(practice=A.PracticeSettings(Path(root), SRC, USER, test_mode=True)))
    r = questions(recs)[0]
    qid, cand = r["item"]["question_id"], r["item"]["answer"]["option_id"]
    q = next(x for x in c.get("/api/practice/questions").json()["questions"] if x["question_id"] == qid)
    wrong = next(o["option_id"] for o in q["options"] if o["option_id"] != cand)
    res = c.post("/api/practice/analysis", json={"question_id": qid, "option_id": wrong, "mode": "provisional"})
    assert res.status_code == 200 and res.json()["answer_candidate"]["provisional"] is True
    assert c.post("/api/practice/analysis", json={"question_id": qid, "option_id": wrong}).status_code == 409
    assert c.post("/api/practice/analysis", json={"question_id": qid, "option_id": cand,
                                                  "mode": "provisional"}).status_code == 409
    assert c.post("/api/practice/analysis", json={"question_id": qid}).status_code == 422
    assert c.post("/api/practice/analysis", content=b"x").status_code == 422
