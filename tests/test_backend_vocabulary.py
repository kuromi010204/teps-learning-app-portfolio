"""Learner vocabulary list v1 (backend/vocabulary.py): the learner's own words with an optional note and a minimal
question reference; nothing generated, no question text stored. Synthetic DOCX, temporary roots and temporary record
directories only."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from backend import practice as P
from backend import practice_records as R
from backend import vocabulary as V
from tests.test_backend_practice import SRC, USER, staged, staging_dir  # noqa: F401  (fixture re-export)

FRONT = Path(__file__).resolve().parents[1] / "frontend"


def files(root):
    return sorted((p.relative_to(root).as_posix(), p.stat().st_size, p.stat().st_mtime_ns)
                  for p in root.rglob("*") if p.is_file())


def setup(staged):
    root, recs, _ = staged
    return root, P.load_practice_set(root, SRC)


def test_add_list_search_update_delete(staged, tmp_path):
    root, ps = setup(staged)
    rec = tmp_path / "rec"
    q1, q2 = ps.questions[0], ps.questions[1]
    before = files(root)
    a = V.add_word(rec, ps, "  Abate ", note="줄어들다", question_id=q1["question_id"], practice_root=root)
    assert a["result"] == "added" and a["entry"]["word"] == "Abate" and a["entry"]["status"] == "new"
    assert a["entry"]["refs"] == [{"source_id": SRC, "question_id": q1["question_id"], "number": 1}]
    V.add_word(rec, ps, "set off", practice_root=root)
    assert files(root) == before                                     # staging/registry/log untouched
    assert (rec / "vocabulary.json").is_file() and not (rec / SRC).exists()
    lst = V.list_words(rec, ps, practice_root=root)
    assert lst["total"] == 2 and lst["counts"] == {"new": 2, "learning": 0, "known": 0}
    assert [e["word"] for e in V.list_words(rec, ps, q="ABA", practice_root=root)["entries"]] == ["Abate"]
    assert [e["word"] for e in V.list_words(rec, ps, q="줄어", practice_root=root)["entries"]] == ["Abate"]
    eid = a["entry"]["entry_id"]
    u = V.update_word(rec, ps, eid, status="learning", note="새 메모", practice_root=root)["entry"]
    assert (u["status"], u["note"]) == ("learning", "새 메모") and u["updated_at"] >= u["created_at"]
    assert [e["word"] for e in V.list_words(rec, ps, status="learning", practice_root=root)["entries"]] == ["Abate"]
    V.update_word(rec, ps, eid, status="known", practice_root=root)
    assert V.list_words(rec, ps, practice_root=root)["counts"]["known"] == 1
    assert V.delete_word(rec, ps, eid, practice_root=root)["total"] == 1
    with pytest.raises(R.RecordsError, match="entry_unknown"):
        V.delete_word(rec, ps, eid, practice_root=root)
    # a second source reference for "set off"
    V.add_word(rec, ps, "Set  Off", question_id=q2["question_id"], practice_root=root)
    e = V.list_words(rec, ps, practice_root=root)["entries"][0]
    assert e["word"] == "set off" and [r["number"] for r in e["refs"]] == [2]


def test_duplicates_keep_one_entry_and_never_overwrite(staged, tmp_path):
    root, ps = setup(staged)
    rec = tmp_path / "rec"
    q1, q2 = ps.questions[0], ps.questions[1]
    V.add_word(rec, ps, "mitigate", note="완화하다", question_id=q1["question_id"], practice_root=root)
    eid = V.list_words(rec, ps, practice_root=root)["entries"][0]["entry_id"]
    V.update_word(rec, ps, eid, status="learning", practice_root=root)
    p = rec / "vocabulary.json"
    raw = p.read_bytes()
    again = V.add_word(rec, ps, "MITIGATE", note="다른 메모", question_id=q1["question_id"], practice_root=root)
    assert again["result"] == "exists" and again["note_ignored"] is True
    assert p.read_bytes() == raw                                     # nothing written for a pure duplicate
    more = V.add_word(rec, ps, "mitigate", question_id=q2["question_id"], practice_root=root)
    assert more["result"] == "exists_ref_added" and more["note_ignored"] is False
    e = V.list_words(rec, ps, practice_root=root)["entries"]
    assert len(e) == 1 and e[0]["note"] == "완화하다" and e[0]["status"] == "learning" and e[0]["word"] == "mitigate"
    assert [r["question_id"] for r in e[0]["refs"]] == [q1["question_id"], q2["question_id"]]
    V.add_word(rec, ps, "mitigate", question_id=q2["question_id"], practice_root=root)
    assert len(V.list_words(rec, ps, practice_root=root)["entries"][0]["refs"]) == 2
    assert V.add_word(rec, ps, "mitigate’s", practice_root=root)["entry"]["word"] == "mitigate's"


@pytest.mark.parametrize("word", ["", "   ", "1999", "a b c d e", "x" * 41, "<b>bold</b>", "end.\nNext one two three",
                                  "hello, world", "ab-", "-ab", "naïve", "단어", 7, None])
def test_invalid_words_are_refused_and_nothing_written(staged, tmp_path, word):
    root, ps = setup(staged)
    rec = tmp_path / "rec"
    with pytest.raises(R.RecordsError, match="word_invalid"):
        V.add_word(rec, ps, word, practice_root=root)
    assert not rec.exists()


def test_a_question_sentence_cannot_be_saved(staged, tmp_path):
    root, ps = setup(staged)
    rec = tmp_path / "rec"
    q = ps.questions[0]
    for text in [q["passage"]["text"], q["stem"]] + [o["text"] for o in q["options"]]:
        if len(text.split()) > V.MAX_WORDS or len(text) > V.MAX_WORD_CHARS or not text[:1].isalpha():
            with pytest.raises(R.RecordsError):
                V.add_word(rec, ps, text, practice_root=root)


def test_other_invalid_inputs(staged, tmp_path):
    root, ps = setup(staged)
    rec = tmp_path / "rec"
    with pytest.raises(R.RecordsError, match="note_invalid"):
        V.add_word(rec, ps, "word", note="x" * 301, practice_root=root)
    with pytest.raises(R.RecordsError, match="note_invalid"):
        V.add_word(rec, ps, "word", note="a\x00b", practice_root=root)
    with pytest.raises(P.PracticeError, match="question_unknown"):
        V.add_word(rec, ps, "word", question_id="rdq_NOPE", practice_root=root)
    eid = V.add_word(rec, ps, "word", practice_root=root)["entry"]["entry_id"]
    with pytest.raises(R.RecordsError, match="status_invalid"):
        V.update_word(rec, ps, eid, status="done", practice_root=root)
    with pytest.raises(R.RecordsError, match="nothing_to_update"):
        V.update_word(rec, ps, eid, practice_root=root)
    with pytest.raises(R.RecordsError, match="status_invalid"):
        V.list_words(rec, ps, status="x", practice_root=root)
    with pytest.raises(R.RecordsError, match="entry_unknown"):
        V.update_word(rec, ps, "voc_0000000000000000", status="known", practice_root=root)


def test_location_rules_and_damaged_file(staged, tmp_path):
    root, ps = setup(staged)
    with pytest.raises(R.RecordsError, match="not_configured"):
        V.add_word(None, ps, "word", practice_root=root)
    with pytest.raises(R.RecordsError, match="records_location_invalid"):
        V.add_word(root / "vocab", ps, "word", practice_root=root)
    with pytest.raises(R.RecordsError, match="records_location_invalid"):
        V.add_word(R.REPO_ROOT / "tmp_vocab", ps, "word", practice_root=root)
    assert not (root / "vocab").exists() and not (R.REPO_ROOT / "tmp_vocab").exists()
    rec = tmp_path / "rec"
    V.add_word(rec, ps, "word", practice_root=root)
    p = rec / "vocabulary.json"
    doc = json.loads(p.read_text(encoding="utf-8"))
    doc["entries"][0]["word"] = "a whole sentence that is far too long to be a word"
    p.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(R.RecordsError, match="vocabulary_unreadable"):
        V.list_words(rec, ps, practice_root=root)
    raw = p.read_bytes()
    with pytest.raises(R.RecordsError, match="vocabulary_unreadable"):
        V.add_word(rec, ps, "other", practice_root=root)
    assert p.read_bytes() == raw


def test_entries_hold_no_question_text(staged, tmp_path):
    root, ps = setup(staged)
    rec = tmp_path / "rec"
    q = ps.questions[0]
    V.add_word(rec, ps, "alpha", note="내 메모", question_id=q["question_id"], practice_root=root)
    doc = json.loads((rec / "vocabulary.json").read_text(encoding="utf-8"))
    assert set(doc["entries"][0]) == V._KEYS and set(doc["entries"][0]["refs"][0]) == {"source_id", "question_id"}
    raw = (rec / "vocabulary.json").read_text(encoding="utf-8")
    for text in [q["passage"]["text"], q["stem"]] + [o["text"] for o in q["options"]]:
        if len(text) > 5:
            assert text not in raw


def test_records_and_statistics_are_unaffected(staged, tmp_path):
    root, ps = setup(staged)
    rec = tmp_path / "rec"
    V.add_word(rec, ps, "alpha", practice_root=root)
    assert R.list_sessions(rec, ps, practice_root=root)["sessions"] == []
    assert R.plan_options(rec, ps, "provisional", practice_root=root)["attempted"] == 0
    assert R.reason_stats(rec, ps, practice_root=root)["bases"]["provisional"]["wrong_attempts"] == 0


# ------------------------------------------------------------------ pages and API

PJS = (FRONT / "practice" / "app.js").read_text(encoding="utf-8")
VJS = (FRONT / "vocabulary" / "app.js").read_text(encoding="utf-8")
VHTML = (FRONT / "vocabulary" / "index.html").read_text(encoding="utf-8")


def test_pages_add_and_manage_words_as_text_only():
    assert '"/api/vocabulary/add"' in PJS and 'id="vocabWord"' in (FRONT / "practice" / "index.html").read_text(
        encoding="utf-8")
    assert '"/api/vocabulary/update"' in VJS and '"/api/vocabulary/delete"' in VJS and '"/api/vocabulary?"' in VJS
    assert '<script src="/vocabulary/app.js"></script>' in VHTML and "자동으로 만들지 않고" in VHTML
    assert "다른 위치에 대신 저장하지 않습니다" in VJS
    for js in (PJS, VJS):
        for forbidden in ("localStorage", "sessionStorage", "innerHTML", "outerHTML", "insertAdjacentHTML",
                          "document.write", "eval("):
            assert forbidden not in js


def test_api_vocabulary_flow(staged, tmp_path):
    pytest.importorskip("fastapi")
    pytest.importorskip("multipart")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    from backend import api as A
    root, ps = setup(staged)
    q = ps.questions[0]
    c = TestClient(A.create_app(practice=A.PracticeSettings(Path(root), SRC, USER, test_mode=True,
                                                            records_path=tmp_path / "rec")))
    r = c.post("/api/vocabulary/add", json={"word": "<script>x</script>"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "word_invalid"
    r = c.post("/api/vocabulary/add", json={"word": "alpha", "note": "<b>메모</b>", "question_id": q["question_id"]})
    assert r.status_code == 200 and r.json()["entry"]["note"] == "<b>메모</b>"        # kept as text, shown as text
    eid = r.json()["entry"]["entry_id"]
    assert c.get("/api/vocabulary?q=alp").json()["entries"][0]["entry_id"] == eid
    assert c.post("/api/vocabulary/update", json={"entry_id": eid, "status": "known"}).json()["entry"]["status"] == "known"
    assert c.post("/api/vocabulary/delete", json={"entry_id": eid}).json()["total"] == 0
    assert c.post("/api/vocabulary/delete", json={"entry_id": eid}).status_code == 404
    assert c.get("/vocabulary").status_code == 200 and c.get("/vocabulary/app.js").status_code == 200
    c2 = TestClient(A.create_app(practice=A.PracticeSettings(Path(root), SRC, USER, test_mode=True)))
    r = c2.post("/api/vocabulary/add", json={"word": "alpha"})
    assert r.status_code == 503 and r.json()["error"]["code"] == "not_configured"
    c3 = TestClient(A.create_app(practice=A.PracticeSettings(Path(root), SRC, USER, test_mode=True,
                                                             records_path=Path(root) / "inside")))
    r = c3.post("/api/vocabulary/add", json={"word": "alpha"})
    assert r.status_code == 503 and r.json()["error"]["code"] == "records_location_invalid"
    assert not (Path(root) / "inside").exists()
