"""User evidence notes for the wrong-answer analysis (backend/analysis_notes.py): written by the user, checked by code
with the A2 rules (quotes must exist in the question, category in the A2 enum and plausible for the type, note bound to
the question and the answer candidate), shown with source and state. Synthetic DOCX, temporary roots and notes files."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from backend import analysis_notes as N
from backend import error_analysis as E
from backend import practice as P
from pipeline.docx_workspace import DocxWorkspace
from pipeline.s4_staging import verify_answer
from tests.test_backend_practice import SRC, USER, staged, staging_dir  # noqa: F401  (fixture re-export)

FRONT = Path(__file__).resolve().parents[1] / "frontend" / "practice"


def files(root):
    return sorted((p.relative_to(root).as_posix(), p.stat().st_size, p.stat().st_mtime_ns)
                  for p in root.rglob("*") if p.is_file())


def setup(staged, idx=0):
    root, recs, _ = staged
    ps = P.load_practice_set(root, SRC)
    q = ps.questions[idx]
    cand = ps._provisional[q["question_id"]]
    wrong = next(o["option_id"] for o in q["options"] if o["option_id"] != cand)
    return root, ps, q, cand, wrong


def quote(q):
    words = q["passage"]["text"].split()
    return " ".join(words[:2])


def test_valid_note_supplies_both_reasons_and_the_category(staged, tmp_path):
    root, ps, q, cand, wrong = setup(staged)
    notes = tmp_path / "notes" / "analysis.json"
    before = files(root)
    N.save_note(notes, ps, q["question_id"], key={"reason": "my reason for the key", "evidence": [quote(q)]},
                author=USER)
    N.save_note(notes, ps, q["question_id"], distractor_option_id=wrong,
                distractor={"reason": "why mine is wrong", "category": "detail_mismatch",
                            "evidence": [q["stem"]]}, author=USER)
    assert files(root) == before                                         # staging/registry/log untouched
    a = E.analyse(ps, q["question_id"], wrong, "provisional", notes_path=notes)
    k, d = a["reasons"]["candidate_is_right_because"], a["reasons"]["chosen_is_wrong_because"]
    assert a["reasons"]["state"] == "user_note_evidence" and a["reasons"]["missing"] == []
    assert k["source"] == "user_note" and k["author"] == USER and k["provisional"] is True
    assert k["evidence"] == [{"quote": quote(q), "found_in": "passage"}]
    assert d["evidence"] == [{"quote": q["stem"], "found_in": "stem"}]
    assert k["checks"]["reasoning_independently_verified"] is False
    assert a["error_categories"]["state"] == "assigned_by_user_note"
    assert a["error_categories"]["assigned"] == {"code": "detail_mismatch", "label": "세부 정보 불일치",
                                                  "source": "user_note"}
    assert a["evidence"]["sufficient"] is True and a["evidence"]["needs_review"] is True
    assert "reasoning_not_independently_verified" in a["evidence"]["reasons"]
    assert "answer_not_independently_verified" in a["evidence"]["reasons"]
    doc = json.loads(notes.read_text(encoding="utf-8"))
    assert doc["schema"] == N.SCHEMA and doc["source_id"] == SRC
    assert doc["notes"][q["question_id"]]["answer_basis"] == "docx_marker"


def test_partial_note_names_what_is_missing(staged, tmp_path):
    root, ps, q, cand, wrong = setup(staged)
    notes = tmp_path / "n.json"
    N.save_note(notes, ps, q["question_id"], key={"reason": "r", "evidence": [quote(q)]}, author=USER)
    a = E.analyse(ps, q["question_id"], wrong, "provisional", notes_path=notes)
    assert a["reasons"]["state"] == "partial_user_note_evidence"
    assert a["reasons"]["missing"] == ["chosen_option_reason_with_quote"]
    assert a["reasons"]["chosen_is_wrong_because"] is None and a["error_categories"]["assigned"] is None
    assert a["evidence"]["sufficient"] is False


@pytest.mark.parametrize("kwargs,code", [
    ({"key": {"reason": "r", "evidence": ["words that are not in the question at all"]}}, "quote_not_in_question"),
    ({"key": {"reason": "r", "evidence": []}}, "evidence_required"),
    ({"key": {"reason": "", "evidence": ["x"]}}, "reason_invalid"),
    ({"key": {"reason": "r", "evidence": ["x"], "extra": 1}}, "part_invalid"),
    ({"distractor": {"reason": "r", "category": "coherence_flow", "evidence": ["What"]}}, "category_not_plausible"),
    ({"distractor": {"reason": "r", "category": "time_pressure", "evidence": ["What"]}}, "category_not_plausible"),
    ({"distractor": {"reason": "r", "category": "made_up", "evidence": ["What"]}}, "category_not_plausible"),
    ({}, "nothing_to_save"),
])
def test_invalid_notes_are_refused_and_nothing_is_written(staged, tmp_path, kwargs, code):
    root, ps, q, cand, wrong = setup(staged)          # question 1 is type "other": coherence_flow is not plausible
    assert q["question_type"] == "other"
    notes = tmp_path / "n.json"
    if "distractor" in kwargs:
        kwargs = {"distractor_option_id": wrong, **kwargs}
    with pytest.raises(N.NotesError, match=code):
        N.save_note(notes, ps, q["question_id"], author=USER, **kwargs)
    assert not notes.exists()


def test_coherence_flow_is_accepted_for_irrelevant_sentence(staged, tmp_path):
    root, ps, q, cand, wrong = setup(staged, idx=1)
    assert q["question_type"] == "irrelevant_sentence"
    notes = tmp_path / "n.json"
    N.save_note(notes, ps, q["question_id"], distractor_option_id=wrong,
                distractor={"reason": "r", "category": "coherence_flow", "evidence": [quote(q)]}, author=USER)
    a = E.analyse(ps, q["question_id"], wrong, "provisional", notes_path=notes)
    assert a["error_categories"]["assigned"]["code"] == "coherence_flow"


def test_option_and_author_rules(staged, tmp_path):
    root, ps, q, cand, wrong = setup(staged)
    notes = tmp_path / "n.json"
    with pytest.raises(N.NotesError, match="option_invalid"):
        N.save_note(notes, ps, q["question_id"], distractor_option_id=cand,
                    distractor={"reason": "r", "category": "detail_mismatch", "evidence": ["What"]}, author=USER)
    with pytest.raises(N.NotesError, match="author_invalid"):
        N.save_note(notes, ps, q["question_id"], key={"reason": "r", "evidence": [quote(q)]}, author="ai")
    with pytest.raises(N.NotesError, match="not_configured"):
        N.save_note(None, ps, q["question_id"], key={"reason": "r", "evidence": [quote(q)]}, author=USER)


def test_note_for_another_candidate_or_question_version_is_stale(staged, tmp_path):
    root, ps, q, cand, wrong = setup(staged)
    notes = tmp_path / "n.json"
    N.save_note(notes, ps, q["question_id"], key={"reason": "r", "evidence": [quote(q)]}, author=USER)
    doc = json.loads(notes.read_text(encoding="utf-8"))
    doc["notes"][q["question_id"]]["answer_option_id"] = wrong
    notes.write_text(json.dumps(doc), encoding="utf-8")
    a = E.analyse(ps, q["question_id"], wrong, "provisional", notes_path=notes)
    assert a["note"] == {"state": "stale", "problem": "answer_candidate_changed"}
    assert a["reasons"]["candidate_is_right_because"] is None
    doc["notes"][q["question_id"]]["answer_option_id"] = cand
    doc["notes"][q["question_id"]]["question_fingerprint"] = "0" * 64
    notes.write_text(json.dumps(doc), encoding="utf-8")
    assert E.analyse(ps, q["question_id"], wrong, "provisional", notes_path=notes)["note"]["problem"] == \
        "question_changed"


def test_edited_quote_in_the_file_is_not_shown(staged, tmp_path):
    root, ps, q, cand, wrong = setup(staged)
    notes = tmp_path / "n.json"
    N.save_note(notes, ps, q["question_id"], key={"reason": "r", "evidence": [quote(q)]}, author=USER)
    doc = json.loads(notes.read_text(encoding="utf-8"))
    doc["notes"][q["question_id"]]["key"]["evidence"] = ["an invented quote"]
    notes.write_text(json.dumps(doc), encoding="utf-8")
    a = E.analyse(ps, q["question_id"], wrong, "provisional", notes_path=notes)
    assert a["note"] == {"state": "invalid", "problem": "quote_not_in_question"}
    assert "note_invalid_quote_not_in_question" in a["evidence"]["reasons"]


def test_after_registry_verification_the_same_note_is_shown_on_the_verified_basis(staged, tmp_path):
    root, recs, passages = staged
    ps0 = P.load_practice_set(root, SRC)
    q0 = ps0.questions[0]
    notes = tmp_path / "n.json"
    N.save_note(notes, ps0, q0["question_id"], key={"reason": "r", "evidence": [quote(q0)]}, author=USER)
    copy = tmp_path / "verified_root"
    shutil.copytree(root, copy)
    rec = next(r for r in recs if r["record_type"] == "reading_question"
               and r["item"]["question_id"] == q0["question_id"])
    with DocxWorkspace(copy, SRC, test_mode=True) as w:
        w.record_decision(verify_answer, rec, passages[rec["item"]["passage_id"]], actor=USER)
    ps = P.load_practice_set(copy, SRC)
    right = ps._answers[q0["question_id"]]
    wrong = next(o["option_id"] for o in q0["options"] if o["option_id"] != right)
    a = E.analyse(ps, q0["question_id"], wrong, "verified", notes_path=notes)
    k = a["reasons"]["candidate_is_right_because"]
    assert k is not None and k["provisional"] is False and k["answer_basis"] == "verified"
    assert "answer_not_independently_verified" not in a["evidence"]["reasons"]


def test_unreadable_notes_file_is_refused(staged, tmp_path):
    root, ps, q, cand, wrong = setup(staged)
    notes = tmp_path / "n.json"
    notes.write_text("{not json", encoding="utf-8")
    with pytest.raises(N.NotesError, match="notes_unreadable"):
        E.analyse(ps, q["question_id"], wrong, "provisional", notes_path=notes)


# ------------------------------------------------------------------ page and API

JS = (FRONT / "app.js").read_text(encoding="utf-8")


def test_page_labels_sources_and_keeps_self_report_local():
    assert 'fetch("/api/practice/notes"' in JS
    assert "출처: 사용자 근거 메모" in JS and "추론 내용은 독립 검증 전" in JS
    assert "자가 보고, 저장 안 함" in JS and "확정 진단 아님" in JS
    assert "selfReport" not in JS[JS.index('fetch("/api/practice/notes"'):JS.index('fetch("/api/practice/notes"') + 400]
    for forbidden in ("localStorage", "sessionStorage", "innerHTML", "eval("):
        assert forbidden not in JS


def test_api_notes_flow(staged, tmp_path):
    pytest.importorskip("fastapi")
    pytest.importorskip("multipart")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    from backend import api as A
    root, ps, q, cand, wrong = setup(staged)
    notes = tmp_path / "n.json"
    c = TestClient(A.create_app(practice=A.PracticeSettings(Path(root), SRC, USER, test_mode=True, notes_path=notes)))
    body = {"question_id": q["question_id"], "option_id": wrong, "mode": "provisional"}
    assert c.post("/api/practice/analysis", json=body).json()["note"]["state"] == "absent"
    r = c.post("/api/practice/notes", json={"question_id": q["question_id"],
                                            "key": {"reason": "r", "evidence": ["not in the question"]}})
    assert r.status_code == 422 and r.json()["error"]["code"] == "quote_not_in_question"
    r = c.post("/api/practice/notes", json={"question_id": q["question_id"],
                                            "key": {"reason": "r", "evidence": [quote(q)]},
                                            "distractor": {"option_id": wrong, "reason": "w",
                                                           "category": "scope_error", "evidence": [q["stem"]]}})
    assert r.status_code == 200 and r.json()["note"]["state"] == "valid"
    a = c.post("/api/practice/analysis", json=body).json()
    assert a["reasons"]["state"] == "user_note_evidence" and a["error_categories"]["assigned"]["code"] == "scope_error"
    c2 = TestClient(A.create_app(practice=A.PracticeSettings(Path(root), SRC, USER, test_mode=True)))
    r = c2.post("/api/practice/notes", json={"question_id": q["question_id"], "key": {"reason": "r", "evidence": ["x"]}})
    assert r.status_code == 503 and r.json()["error"]["code"] == "not_configured"
