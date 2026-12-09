"""Synthetic builders for the ST-2 tests (staging 2.2, registry, decision log). Invented text only."""

from __future__ import annotations

import copy
import json
from pathlib import Path

from pipeline.s4_registry import Candidate, item_content_fingerprint, random_id, text_fp

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / "tests" / "fixtures" / "synthetic"
SHA_A = "a" * 64
SHA_B = "b" * 64
SRC = "src_vocabulary"
TS = "2026-11-14T00:00:00+00:00"
USER = "user:tester"


def fx(name: str) -> dict:
    return json.loads((FIX / name).read_text(encoding="utf-8"))


def ingest_21(**extra) -> dict:
    # requires_human_review = true: under 2.1 a record without `discrepancies` must be flagged (report R-2)
    d = {"source_sha256": SHA_A, "source_pages": [7], "pipeline_version": "m1-tesseract-0.5",
         "checks": [{"check_id": "O1", "category": "options", "result": "pass"}], "requires_human_review": True}
    d.update(extra)
    return d


def wrap_21(item: dict) -> dict:
    return {"schema_version": "2.1", "synthetic": True, "record_type": item["kind"], "item": copy.deepcopy(item),
            "ingest": ingest_21()}


def unapproved(item: dict) -> dict:
    """The fixture item with content review and answer verification removed (as S4 would emit it)."""
    it = copy.deepcopy(item)
    it["review"] = {"status": "needs_review"}
    a = it.get("answer")
    if a and a.get("status") == "verified":
        a["status"] = "review_required"
        a.pop("verification", None)
    return it


def vocab_item(*, question_id: str | None = None, option_ids: list[str] | None = None,
               labels="abcd", texts=("diligent", "hesitant", "plentiful", "brittle"),
               sentence="The clerk was so [[BLANK]] that she filed every form on time.") -> dict:
    option_ids = option_ids or [random_id("opt") for _ in range(4)]
    return {"schema_version": "2.1", "kind": "vocabulary_question", "synthetic": True,
            "question_id": question_id or random_id("vcq"), "question_type": "sentence_blank",
            "context": {"format": "sentence", "text": sentence},
            "options": [{"option_id": o, "label": lab, "text": t} for o, lab, t in zip(option_ids, labels, texts)],
            "review": {"status": "needs_review"}}


def reading_pair(*, passage_text="The town library opened a new reading room in May. It closes on Sundays."):
    passage = {"schema_version": "2.1", "kind": "reading_passage", "synthetic": True,
               "passage_id": random_id("rdp"), "format": "prose", "text": passage_text,
               "review": {"status": "needs_review"}}
    q = {"schema_version": "2.1", "kind": "reading_question", "synthetic": True, "question_id": random_id("rdq"),
         "passage_id": passage["passage_id"], "question_type": "detail", "stem_polarity": "positive",
         "stem": "When did the reading room open?",
         "options": [{"option_id": random_id("opt"), "label": lab, "text": t}
                     for lab, t in zip("abcd", ("In March", "In May", "In June", "In July"))],
         "review": {"status": "needs_review"}}
    q["answer"] = {"option_id": q["options"][1]["option_id"], "status": "review_required", "origin": "answer_key"}
    return passage, q


def ingest_22(item_key: str, **extra) -> dict:
    d = ingest_21()
    d.update({"item_key": item_key, "words_ref": [], "approvals": {}, "provenance": {"status": "not_available"},
              "critical_tokens": [], "corrections": [], "language_segments": []})
    d.update(extra)
    return d


def rec_22(item: dict, item_key: str, *, answer_state: str | None = None, **extra) -> dict:
    ing = ingest_22(item_key, **extra)
    if item["kind"] != "reading_passage":
        ing["answer_state"] = answer_state or ("present" if "answer" in item else "pending")
    return {"schema_version": "2.2", "synthetic": True, "record_type": item["kind"], "item": copy.deepcopy(item),
            "ingest": ing}


def draft_22(item_key: str = f"k2|dr|{SRC}|p020|R|seg02", **extra) -> dict:
    ing = ingest_22(item_key, region_bbox=[10, 20, 300, 140],
                    checks=[{"check_id": "O2", "category": "options", "result": "fail", "detail": "3 options"}],
                    requires_human_review=True,
                    draft_reasons=[{"code": "option_count", "detail": "3 of 4 options", "inferred": None}])
    ing.update(extra)
    return {"schema_version": "2.2", "synthetic": True, "record_type": "draft",
            "item": {"draft_kind": "vocabulary_question",
                     "fields": {"context": {"format": "sentence", "text": "A short [[BLANK]] line."},
                                "options": [{"slot": 1, "label": "a", "text": "one"}]},
                     "text": "A short [[BLANK]] line. (a) one (b) two (c) three"},
            "ingest": ing}


def vq_key(page: int = 7, col: str = "L", n: int = 3, src: str = SRC) -> str:
    return f"k2|vq|{src}|p{page:03d}|{col}|n{n:02d}"


def candidate(item: dict, key: str, *, sha: str = SHA_A, page: int = 7, anchors=None, draft_key=None) -> Candidate:
    anchors = anchors or [[0.0, 0.1 * i, 0.2, 0.1 * i + 0.05] for i in range(len(item.get("options", [])))]
    opts = tuple({"slot": s, "rel_bbox": a, "text_fp": text_fp(o["text"])}
                 for s, (o, a) in enumerate(zip(item.get("options", []), anchors), start=1))
    return Candidate(item_key=key, kind=item["kind"], source_sha256=sha, page=page,
                     region_bbox=(10.0, 20.0, 300.0, 140.0), content_fingerprint=item_content_fingerprint(item),
                     options=opts, draft_item_key=draft_key)


# ------------------------------------------------------------------ Schema 2.3 DOCX builders (invented text)

DOCX_SRC = "src_weekly_docx_test"
SHA_DOCX = "c" * 64
DOC_FP = "d" * 64
RP23_KEY = f"k2|rp|{DOCX_SRC}|g007"
RQ23_KEY = f"k2|rq|{DOCX_SRC}|g007|q01"


def docx_paragraphs(passage: dict, question: dict, *, marker: str = "tab") -> dict:
    """Source paragraphs {index: text} for a reading pair, as a DOCX parser would read them: directive 20,
    passage 21, empty 22, labelled stem 23, options 24-27 (a Tab before the marked option's label when
    `marker` is 'tab'; an indent marker is a paragraph property, not text)."""
    paras = {20: "1. Read the passage and answer the question.", 21: passage["text"], 22: "",
             23: "Q: " + question["stem"]}
    for i, o in enumerate(question["options"]):
        lead = " \t" if marker == "tab" and o["option_id"] == question["answer"]["option_id"] else " "
        paras[24 + i] = f"{lead}({o['label']}) {o['text']}"
    return paras


def docx_ref(rng, **extra) -> dict:
    d = {"format": "docx", "normalization": "docnorm/1", "document_fingerprint": DOC_FP, "paragraph_count": 60,
         "paragraph_index_range": list(rng), "containers": ["body"], "group_ordinal": 7,
         "directive_class": "answer_each_question", "parser_version": "docx-parser/test"}
    d.update(extra)
    return d


def _docx_ingest(item_key: str, ref: dict, prov: dict, **extra) -> dict:
    d = {"source_kind": "docx", "source_sha256": SHA_DOCX, "source_ref": ref, "pipeline_version": "docx-ingest/test",
         "checks": [{"check_id": "S1", "category": "structure", "result": "pass"}], "requires_human_review": False,
         "item_key": item_key, "approvals": {}, "provenance": prov}
    d.update(extra)
    return d


def docx_passage_rec(passage: dict, paras: dict) -> dict:
    text = passage["text"]
    prov = {"status": "complete",
            "fields": {"text": [{"span": [0, len(text)], "src": "para", "para": 21, "chars": [0, len(text)]}]},
            "excluded": [{"para": 20, "chars": [0, len(paras[20])], "reason": "directive"}]}
    return {"schema_version": "2.3", "synthetic": True, "record_type": "reading_passage",
            "item": copy.deepcopy(passage), "ingest": _docx_ingest(RP23_KEY, docx_ref([20, 23]), prov)}


def docx_question_rec(question: dict, paras: dict, *, marker: str = "tab") -> dict:
    stem = question["stem"]
    fields = {"stem": [{"span": [0, len(stem)], "src": "para", "para": 23, "chars": [3, 3 + len(stem)]}]}
    excluded = [{"para": 23, "chars": [0, 3], "reason": "question_label"}]
    for slot, o in enumerate(question["options"], start=1):
        p = 23 + slot
        t = paras[p]
        li = t.index("(") + 1
        ts = li + 3
        fields[f"options[slot={slot}].label"] = [{"span": [0, 1], "src": "para", "para": p, "chars": [li, li + 1]}]
        fields[f"options[slot={slot}].text"] = [{"span": [0, len(o["text"])], "src": "para", "para": p,
                                                 "chars": [ts, ts + len(o["text"])]}]
        excluded += [{"para": p, "chars": [0, li], "reason": "label_token"},
                     {"para": p, "chars": [li + 1, ts], "reason": "label_token"}]
    answer_slot = [o["option_id"] for o in question["options"]].index(question["answer"]["option_id"])
    source = {"kind": "docx_marker", "marker": "tab", "marker_paragraph_index": 24 + answer_slot,
              "first_line_twips": None}
    if marker == "first_line_indent":
        source.update(marker="first_line_indent", first_line_twips=800)
    ref = docx_ref([23, 28], question_ordinal=1, option_paragraph_indices=[24, 25, 26, 27])
    ing = _docx_ingest(RQ23_KEY, ref, {"status": "complete", "fields": fields, "excluded": excluded},
                       answer_state="present", answer_source=source)
    return {"schema_version": "2.3", "synthetic": True, "record_type": "reading_question",
            "item": copy.deepcopy(question), "ingest": ing}


def docx_reading(*, marker: str = "tab"):
    """(passage record, question record, paragraphs) — a valid Schema 2.3 DOCX reading pair."""
    p, q = reading_pair()
    paras = docx_paragraphs(p, q, marker=marker)
    return docx_passage_rec(p, paras), docx_question_rec(q, paras, marker=marker), paras
