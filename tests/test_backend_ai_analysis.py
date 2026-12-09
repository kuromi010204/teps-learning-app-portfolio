"""Pre-generated AI option analysis (backend/ai_analysis.py): read-only local file, checked by code with the A2 rules
(quotes in the question, plausible traps only on wrong options, agreement with the candidate, binding to the question
content and candidate), shown as "AI 작성 · 검토 전". Synthetic DOCX, temporary roots and analysis files only."""

from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path

import pytest

from backend import ai_analysis as AI
from backend import error_analysis as E
from backend import practice as P
from pipeline.docx_workspace import DocxWorkspace
from pipeline.s4_staging import verify_answer
from tests.test_backend_practice import SRC, USER, staged, staging_dir  # noqa: F401  (fixture re-export)

FRONT = Path(__file__).resolve().parents[1] / "frontend" / "practice"


def files(root):
    return sorted((p.relative_to(root).as_posix(), p.stat().st_size, p.stat().st_mtime_ns)
                  for p in root.rglob("*") if p.is_file())


def item_for(ps, q, **over):
    cand = ps._answers.get(q["question_id"]) or ps._provisional[q["question_id"]]
    words = q["passage"]["text"].split()
    opts = {}
    for o in q["options"]:
        fits = o["option_id"] == cand
        opts[o["option_id"]] = {"assessment": "fits" if fits else "does_not_fit",
                                "explanation": "설명 " + o["label"],
                                "evidence": [" ".join(words[:2]) if fits else o["text"]],
                                "traps": [] if fits else ["detail_mismatch"]}
    it = {"question_fingerprint": ps._fingerprints[q["question_id"]], "answer_option_id": cand,
          "answer_basis": "verified" if q["question_id"] in ps._answers else "docx_marker",
          "status": "analysed", "review_reasons": [], "question_kind": "detail", "task": "무엇을 묻는지",
          "agrees_with_candidate": True, "options": opts, "review": {"state": "unreviewed"}}
    it.update(over)
    return it


def write(path, items, source=SRC):
    path.write_text(json.dumps({"schema": AI.SCHEMA, "source_id": source,
                                "generator": {"kind": "ai", "by": "test", "model": "test", "created_at": "2026-12-08"},
                                "items": items}), encoding="utf-8")
    return path


def setup(staged, idx=0):
    root, recs, _ = staged
    ps = P.load_practice_set(root, SRC)
    q = ps.questions[idx]
    cand = ps._provisional[q["question_id"]]
    wrong = next(o["option_id"] for o in q["options"] if o["option_id"] != cand)
    return root, ps, q, cand, wrong


def test_valid_analysis_is_shown_per_option_after_a_scored_check(staged, tmp_path):
    root, ps, q, cand, wrong = setup(staged)
    path = write(tmp_path / "ai.json", {q["question_id"]: item_for(ps, q)})
    before = files(root)
    out = AI.explanation(ps, q["question_id"], cand, "provisional", path=path)
    assert files(root) == before
    ai = out["ai"]
    assert out["correct"] is True and ai["state"] == "valid" and ai["status"] == "analysed"
    assert ai["label"] == "AI 작성 · 검토 전" and ai["source"] == "ai" and ai["provisional"] is True
    assert [o["option_id"] for o in ai["options"]] == [o["option_id"] for o in q["options"]]
    c = next(o for o in ai["options"] if o["is_candidate"])
    assert c["option_id"] == cand and c["is_chosen"] and c["analysis"]["assessment"] == "fits"
    assert c["analysis"]["evidence"][0]["found_in"] == "passage" and c["analysis"]["traps"] == []
    w = next(o for o in ai["options"] if o["option_id"] == wrong)
    assert w["analysis"]["evidence"][0]["found_in"] == f"option:{wrong}"
    assert w["analysis"]["traps"] == [{"code": "detail_mismatch", "label": "세부 정보 불일치"}]


def test_explanation_needs_a_scored_check(staged, tmp_path):
    root, ps, q, cand, wrong = setup(staged)
    path = write(tmp_path / "ai.json", {q["question_id"]: item_for(ps, q)})
    with pytest.raises(P.PracticeError, match="not_scored"):
        AI.explanation(ps, q["question_id"], cand, "verified", path=path)   # nothing verified: candidate not revealed


def test_wrong_answer_analysis_takes_reasons_and_traps_from_ai_first(staged, tmp_path):
    root, ps, q, cand, wrong = setup(staged)
    path = write(tmp_path / "ai.json", {q["question_id"]: item_for(ps, q)})
    a = E.analyse(ps, q["question_id"], wrong, "provisional", ai_path=path)
    assert a["reasons"]["state"] == "ai_analysis" and a["reasons"]["missing"] == []
    d, k = a["reasons"]["chosen_is_wrong_because"], a["reasons"]["candidate_is_right_because"]
    assert d["source"] == "ai" and d["label"] == "AI 작성 · 검토 전" and d["checks"]["reviewed_by_human"] is False
    assert k["provisional"] is True and k["answer_basis"] == "docx_marker"
    assert a["error_categories"]["state"] == "suggested_by_ai"
    assert a["error_categories"]["ai_traps"] == [{"code": "detail_mismatch", "label": "세부 정보 불일치",
                                                  "source": "ai"}]
    assert a["error_categories"]["assigned"] is None
    assert "ai_analysis_unreviewed" in a["evidence"]["reasons"]
    assert "answer_not_independently_verified" in a["evidence"]["reasons"]
    assert a["ai"]["state"] == "valid"


@pytest.mark.parametrize("mutate,problem", [
    (lambda it, q, c, w: it["options"][w].update(evidence=["an invented sentence"]), "quote_not_in_question"),
    (lambda it, q, c, w: it["options"][w].update(evidence=[]), "evidence_required"),
    (lambda it, q, c, w: it["options"][w].update(traps=["coherence_flow"]), "trap_not_plausible"),
    (lambda it, q, c, w: it["options"][w].update(traps=["time_pressure"]), "trap_not_plausible"),
    (lambda it, q, c, w: it["options"][w].update(traps=["negation_missed"]), "trap_not_plausible"),
    (lambda it, q, c, w: it["options"][c].update(traps=["detail_mismatch"]), "trap_not_plausible"),
    (lambda it, q, c, w: it["options"][c].update(assessment="does_not_fit"), "agreement_invalid"),
    (lambda it, q, c, w: it["options"][w].update(assessment="fits", traps=[]), "agreement_invalid"),
    (lambda it, q, c, w: it["options"].pop(w), "option_missing"),
    (lambda it, q, c, w: it["options"][w].update(explanation=""), "option_invalid"),
    (lambda it, q, c, w: it.update(agrees_with_candidate=False), "agreement_invalid"),
    (lambda it, q, c, w: it.update(status="needs_review"), "status_invalid"),
    (lambda it, q, c, w: it.update(review_reasons=["made_up"]), "status_invalid"),
    (lambda it, q, c, w: it.update(question_kind="made_up"), "task_invalid"),
    (lambda it, q, c, w: it.update(extra=1), "item_invalid"),
])
def test_items_failing_a_check_are_not_shown(staged, tmp_path, mutate, problem):
    root, ps, q, cand, wrong = setup(staged)
    it = item_for(ps, q)
    mutate(it, q, cand, wrong)
    path = write(tmp_path / "ai.json", {q["question_id"]: it})
    a = AI.analysis_for(path, ps, q["question_id"])
    assert (a["state"], a["problem"]) == ("invalid", problem)
    v = AI.explanation(ps, q["question_id"], cand, "provisional", path=path)["ai"]
    assert v["state"] == "invalid" and "options" not in v
    ea = E.analyse(ps, q["question_id"], wrong, "provisional", ai_path=path)
    assert ea["reasons"]["chosen_is_wrong_because"] is None
    assert f"ai_invalid_{problem}" in ea["evidence"]["reasons"]


def test_needs_review_is_shown_with_reasons_and_partial_options(staged, tmp_path):
    root, ps, q, cand, wrong = setup(staged)
    it = item_for(ps, q, status="needs_review", review_reasons=["evidence_insufficient"])
    it["options"][wrong] = {"assessment": "unclear", "explanation": "근거 부족", "evidence": [], "traps": []}
    del it["options"][next(o["option_id"] for o in q["options"] if o["option_id"] not in (cand, wrong))]
    path = write(tmp_path / "ai.json", {q["question_id"]: it})
    v = AI.explanation(ps, q["question_id"], wrong, "provisional", path=path)["ai"]
    assert v["status"] == "needs_review" and v["review_reasons"] == ["evidence_insufficient"]
    assert sum(1 for o in v["options"] if o["analysis"] is None) == 1
    a = E.analyse(ps, q["question_id"], wrong, "provisional", ai_path=path)
    assert a["reasons"]["chosen_is_wrong_because"] is None          # "unclear" is not a reason
    assert a["reasons"]["state"] == "partial_ai_analysis"
    assert "ai_needs_review" in a["evidence"]["reasons"] and "ai_review_evidence_insufficient" in a["evidence"]["reasons"]


def test_disputed_candidate_withholds_the_explanations(staged, tmp_path):
    root, ps, q, cand, wrong = setup(staged)
    it = item_for(ps, q, status="needs_review", review_reasons=["candidate_disputed"], agrees_with_candidate=False)
    path = write(tmp_path / "ai.json", {q["question_id"]: it})
    v = AI.explanation(ps, q["question_id"], cand, "provisional", path=path)["ai"]
    assert v["explanations_withheld"] is True and all(o["analysis"] is None for o in v["options"])
    a = E.analyse(ps, q["question_id"], wrong, "provisional", ai_path=path)
    assert a["reasons"]["state"] == "explanation_source_missing"
    assert "ai_review_candidate_disputed" in a["evidence"]["reasons"]


def test_stale_absent_and_unreadable(staged, tmp_path):
    root, ps, q, cand, wrong = setup(staged)
    it = item_for(ps, q, answer_option_id=wrong)
    path = write(tmp_path / "ai.json", {q["question_id"]: it})
    assert AI.analysis_for(path, ps, q["question_id"])["problem"] == "answer_candidate_changed"
    it = item_for(ps, q, question_fingerprint="0" * 64)
    write(path, {q["question_id"]: it})
    assert AI.analysis_for(path, ps, q["question_id"])["problem"] == "question_changed"
    write(path, {})
    assert AI.analysis_for(path, ps, q["question_id"])["state"] == "absent"
    write(path, {q["question_id"]: item_for(ps, q)}, source="src_docx_other")
    assert AI.analysis_for(path, ps, q["question_id"]) == {"state": "unavailable", "problem": "ai_analysis_unreadable"}
    assert AI.analysis_for(tmp_path / "none.json", ps, q["question_id"])["problem"] == "ai_analysis_missing"
    assert AI.analysis_for(None, ps, q["question_id"])["state"] == "not_configured"


def test_irrelevant_sentence_accepts_coherence_flow(staged, tmp_path):
    root, ps, q, cand, wrong = setup(staged, idx=1)
    it = item_for(ps, q, question_kind="irrelevant_sentence")
    it["options"][wrong]["traps"] = ["coherence_flow"]
    path = write(tmp_path / "ai.json", {q["question_id"]: it})
    assert AI.analysis_for(path, ps, q["question_id"])["state"] == "valid"


def test_after_registry_verification_the_analysis_is_shown_on_the_verified_basis(staged, tmp_path):
    root, recs, passages = staged
    ps0 = P.load_practice_set(root, SRC)
    q0 = ps0.questions[0]
    path = write(tmp_path / "ai.json", {q0["question_id"]: item_for(ps0, q0)})
    copy_root = tmp_path / "verified_root"
    shutil.copytree(root, copy_root)
    rec = next(r for r in recs if r["record_type"] == "reading_question"
               and r["item"]["question_id"] == q0["question_id"])
    with DocxWorkspace(copy_root, SRC, test_mode=True) as w:
        w.record_decision(verify_answer, rec, passages[rec["item"]["passage_id"]], actor=USER)
    ps = P.load_practice_set(copy_root, SRC)
    right = ps._answers[q0["question_id"]]
    v = AI.explanation(ps, q0["question_id"], right, "verified", path=path)["ai"]
    assert v["state"] == "valid" and v["provisional"] is False


def test_summary_counts_without_text(staged, tmp_path):
    root, ps, q, cand, wrong = setup(staged)
    q2 = ps.questions[1]
    bad = item_for(ps, q2)
    bad["options"][next(iter(bad["options"]))]["evidence"] = ["nowhere at all"]
    path = write(tmp_path / "ai.json", {q["question_id"]: item_for(ps, q), q2["question_id"]: bad, "q_unknown": {}})
    s = AI.summary(path, ps)
    assert s["counts"]["analysed"] == 1 and s["counts"]["invalid"] == 1 and s["unknown_items"] == 1
    assert s["problems"] == {"quote_not_in_question": 1}
    text = json.dumps(s)
    for o in q["options"]:
        assert o["text"] not in text


# ------------------------------------------------------------------ page and API

JS = (FRONT / "app.js").read_text(encoding="utf-8")


def test_page_labels_the_ai_analysis():
    assert '"/api/practice/explanation"' in JS and "선택지별 분석 보기" in JS
    assert 'const AI_LABEL = "AI 분석 · 검토 전"' in JS and "검토 필요" in JS      # B25: short, shown once per box
    assert JS.count("AI_LABEL") == 2 and "확정 진단 아님" in JS and "이 문항의 AI 분석 자료가 없습니다" in JS
    assert "확정 진단이 아닙니다" in (FRONT / "index.html").read_text(encoding="utf-8")
    for forbidden in ("localStorage", "sessionStorage", "innerHTML", "eval("):
        assert forbidden not in JS


def test_api_explanation_and_analysis(staged, tmp_path):
    pytest.importorskip("fastapi")
    pytest.importorskip("multipart")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    from backend import api as A
    root, ps, q, cand, wrong = setup(staged)
    path = write(tmp_path / "ai.json", {q["question_id"]: item_for(ps, q)})
    c = TestClient(A.create_app(practice=A.PracticeSettings(Path(root), SRC, USER, test_mode=True, ai_path=path)))
    r = c.post("/api/practice/explanation", json={"question_id": q["question_id"], "option_id": cand,
                                                  "mode": "provisional"})
    assert r.status_code == 200 and r.json()["ai"]["status"] == "analysed"
    r = c.post("/api/practice/explanation", json={"question_id": q["question_id"], "option_id": cand})
    assert r.status_code == 409 and r.json()["error"]["code"] == "not_scored"
    r = c.post("/api/practice/analysis", json={"question_id": q["question_id"], "option_id": wrong,
                                               "mode": "provisional"})
    assert r.json()["reasons"]["state"] == "ai_analysis"
    c2 = TestClient(A.create_app(practice=A.PracticeSettings(Path(root), SRC, USER, test_mode=True)))
    r = c2.post("/api/practice/explanation", json={"question_id": q["question_id"], "option_id": cand,
                                                   "mode": "provisional"})
    assert r.json()["ai"]["state"] == "not_configured"


def test_settings_read_the_ai_file_from_the_environment(monkeypatch, tmp_path):
    pytest.importorskip("fastapi")
    from backend import api as A
    monkeypatch.setenv("TEPS_PRACTICE_DOCX_ROOT", str(tmp_path))
    monkeypatch.setenv("TEPS_PRACTICE_SOURCE_ID", SRC)
    monkeypatch.setenv("TEPS_AI_ANALYSIS", str(tmp_path / "ai.json"))
    assert A.PracticeSettings.from_env().ai_path == tmp_path / "ai.json"
    monkeypatch.delenv("TEPS_AI_ANALYSIS")
    assert A.PracticeSettings.from_env().ai_path is None


def test_cli_prints_counts_only(staged, tmp_path, capsys):
    root, ps, q, cand, wrong = setup(staged)
    path = write(tmp_path / "ai.json", {q["question_id"]: item_for(ps, q)})
    assert AI._main([str(root), SRC, str(path)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["counts"]["analysed"] == 1 and out["counts"]["absent"] == len(ps.questions) - 1


# ------------------------------------------------------------------ B17: absence judgments and observed features

def test_absence_and_observed_features_are_carried_and_labelled(staged, tmp_path):
    root, ps, q, cand, wrong = setup(staged)
    it = item_for(ps, q, observed_features=["negative_stem"])
    it["options"][wrong]["absence"] = True
    path = write(tmp_path / "ai.json", {q["question_id"]: it})
    v = AI.explanation(ps, q["question_id"], wrong, "provisional", path=path)["ai"]
    assert v["observed_features"] == ["negative_stem"]
    row = next(o for o in v["options"] if o["option_id"] == wrong)
    assert row["analysis"]["absence"] is True
    assert next(o for o in v["options"] if o["is_candidate"])["analysis"]["absence"] is False
    a = E.analyse(ps, q["question_id"], wrong, "provisional", ai_path=path)
    assert a["reasons"]["chosen_is_wrong_because"]["absence"] is True
    s = AI.summary(path, ps)
    assert s["counts"]["absence_options"] == 1 and s["observed_features"] == {"negative_stem": 1}
    assert s["counts"]["options_shown"] == 4


def test_observed_features_never_widen_the_trap_rules(staged, tmp_path):
    root, ps, q, cand, wrong = setup(staged)            # staged type "other": connector_logic stays implausible
    it = item_for(ps, q, observed_features=["connector_blank"])
    it["options"][wrong]["traps"] = ["connector_logic"]
    path = write(tmp_path / "ai.json", {q["question_id"]: it})
    assert AI.analysis_for(path, ps, q["question_id"])["problem"] == "trap_not_plausible"


@pytest.mark.parametrize("mutate,problem", [
    (lambda it, c, w: it["options"][c].update(absence=True), "absence_invalid"),
    (lambda it, c, w: it["options"][w].update(absence="yes"), "absence_invalid"),
    (lambda it, c, w: it.update(observed_features=["made_up"]), "features_invalid"),
    (lambda it, c, w: it.update(observed_features="negative_stem"), "features_invalid"),
])
def test_invalid_absence_or_features_are_not_shown(staged, tmp_path, mutate, problem):
    root, ps, q, cand, wrong = setup(staged)
    it = item_for(ps, q)
    mutate(it, cand, wrong)
    path = write(tmp_path / "ai.json", {q["question_id"]: it})
    a = AI.analysis_for(path, ps, q["question_id"])
    assert (a["state"], a["problem"]) == ("invalid", problem)


def test_page_labels_absence_and_features():
    assert "부재 판단" in JS and "입증 아님" in JS and '"문항 특성: "' in JS
