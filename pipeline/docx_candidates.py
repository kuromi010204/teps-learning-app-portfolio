"""DOCX parser S5: candidates (DOCX_PARSER_SPEC rev. 2 §3, §4.3, §4.4; PD-01, PD-06, PD-07).

Connects the S3 result (`pipeline.docx_normalize.NormalizedGroup`) to Registry v2. Three pure functions, no writes:

- `run_document(parsed, groups, census=None)`: the run document of the matching contract (§4.4) for
  `DocxWorkspace.compute_plan`. Draft groups are left out (PD-06); the other groups keep their document ordinals
  (gaps allowed). `census` is the S4 result `{"census": …, "group_census": {ordinal: …}}`; S4 is not implemented
  (PU-06 open), so `None` is accepted and the plan then reports "run document has no census" (L1/L2 off).
- `record_drafts(groups)`: the ID-less record drafts of the non-draft groups (dry-run `proposed_records.json`
  `records`, §9.2): keys, kinds, classes, ranges and content fingerprints only, no text.
- `build_staging_records(groups, registry, doc_seq)`: complete Schema 2.3 staging records, after the plan was
  confirmed, with the IDs the registry assigned to each key. The answer is `{option_id, origin: "answer_key",
  status: "review_required"}` with `answer_state = "present"` (PD-07); nothing here produces "verified".
  Writing stays with the existing `DocxWorkspace.write_staging_record`.

Draft groups never become run-document entries or staging records: Registry v2 has no draft entry and
`write_staging_record` needs IDs (X-7). Their status and reason codes stay in the S3 result (and the preview /
review list). Errors are `DocxParserInternalError` with a fixed code (no text).
"""

from __future__ import annotations

import copy

from contracts.validate import validate
from pipeline.docx_matching import validate_run_document
from pipeline.docx_package import DocxParserInternalError
from pipeline.docx_registry import NORMALIZATION, DocxRegistryError, parse_docx_key
from pipeline.s4_registry import item_content_fingerprint

__all__ = ["run_document", "record_drafts", "build_staging_records"]


def _normal(groups) -> list:
    return [g for g in groups if g.draft is None]


def _source_id(groups) -> str | None:
    for g in _normal(groups):
        return parse_docx_key(g.passage["item_key"])[1]
    return None


def _anchor(g, q: dict | None = None) -> dict:
    a = {"group_ordinal": g.group_ordinal, "paragraph_index_range": list(g.paragraph_index_range),
         "group_fingerprint": g.group_fingerprint}
    if q is not None:
        ref = q["source_ref"]
        a["question_ordinal"] = ref["question_ordinal"]
        a["option_paragraph_indices"] = list(ref["option_paragraph_indices"])
    return a


def run_document(parsed, groups, census: dict | None = None) -> dict:
    """§4.4. `parsed` is the S1 `ParsedDocument`; `groups` the S3 `NormalizedGroup`s (all of them)."""
    gc = (census or {}).get("group_census") or {}
    out = []
    for g in _normal(groups):
        qs = []
        for q in g.questions:
            opts = q["item"]["options"]
            if len(q["option_text_fps"]) != len(opts):
                raise DocxParserInternalError("candidates_option_fps")
            qs.append({"item_key": q["item_key"], "content_fingerprint": q["content_fingerprint"],
                       "options": [{"slot": o["slot"], "text_fp": fp} for o, fp in zip(opts, q["option_text_fps"])],
                       "answer_slot": q["answer_slot"], "anchor": _anchor(g, q)})
        out.append({"group_ordinal": g.group_ordinal, "group_fingerprint": g.group_fingerprint,
                    "directive_class": g.directive_class, "group_census": gc.get(g.group_ordinal),
                    "passage": {"item_key": g.passage["item_key"],
                                "content_fingerprint": g.passage["content_fingerprint"], "anchor": _anchor(g)},
                    "questions": qs})
    doc = {"source_sha256": parsed.source_sha256, "normalization": NORMALIZATION,
           "document_fingerprint": parsed.document_fingerprint, "paragraph_count": parsed.paragraph_count,
           "parser_version": parsed.parser_version, "census": (census or {}).get("census"), "groups": out}
    src = _source_id(groups)
    if src is not None:
        try:
            validate_run_document(doc, src)
        except DocxRegistryError:
            raise DocxParserInternalError("candidates_run_document") from None
    return doc


def record_drafts(groups) -> list[dict]:
    """ID-less record drafts of the non-draft groups, in document order (passage, then its questions)."""
    out = []
    for g in _normal(groups):
        for kind, rec in [("reading_passage", g.passage)] + [("reading_question", q) for q in g.questions]:
            out.append({"item_key": rec["item_key"], "record_type": kind, "directive_class": g.directive_class,
                        "paragraph_index_range": list(g.paragraph_index_range),
                        "content_fingerprint": rec["content_fingerprint"]})
    return out


def _ingest(rec: dict, source_sha256: str, extra: dict | None = None) -> dict:
    ing = {"source_kind": "docx", "source_sha256": source_sha256, "source_ref": copy.deepcopy(rec["source_ref"]),
           "pipeline_version": rec["source_ref"]["parser_version"], "checks": copy.deepcopy(rec["checks"]),
           "requires_human_review": bool(rec["requires_human_review"]), "item_key": rec["item_key"],
           "approvals": {}, "provenance": copy.deepcopy(rec["provenance"])}
    ing.update(extra or {})
    return ing


def _entry(registry, key: str, kind: str) -> dict:
    iid = registry.owner(key)
    e = registry.entry(iid) if iid else None
    if e is None or e.get("kind") != kind or e.get("item_key") != key:
        raise DocxParserInternalError("candidates_no_registry_entry")
    return e


def build_staging_records(groups, registry, doc_seq: int, *, synthetic: bool = False) -> list[dict]:
    """Schema 2.3 records for every non-draft group: [passage, its questions…] in document order. Needs the plan
    of document `doc_seq` to be confirmed (every key owned by a registry entry). Each record is checked with the
    existing validator before it is returned; any failure is an internal error."""
    doc = registry.document(doc_seq)
    if doc is None:
        raise DocxParserInternalError("candidates_no_document")
    out = []
    for g in _normal(groups):
        if g.passage["source_ref"]["document_fingerprint"] != doc["document_fingerprint"]:
            raise DocxParserInternalError("candidates_document_mismatch")
        pe = _entry(registry, g.passage["item_key"], "reading_passage")
        pitem = {"schema_version": "2.1", "kind": "reading_passage", "synthetic": synthetic,
                 "passage_id": pe["item_id"], "format": g.passage["item"]["format"],
                 "text": g.passage["item"]["text"], "review": {"status": "needs_review"}}
        if item_content_fingerprint(pitem) != g.passage["content_fingerprint"]:
            raise DocxParserInternalError("candidates_content_fingerprint")
        prec = {"schema_version": "2.3", "synthetic": synthetic, "record_type": "reading_passage", "item": pitem,
                "ingest": _ingest(g.passage, doc["source_sha256"])}
        recs = [(prec, None)]
        for q in g.questions:
            qe = _entry(registry, q["item_key"], "reading_question")
            by_slot = {o["slot"]: o["option_id"] for o in qe["options"] if o.get("status", "active") == "active"}
            opts = q["item"]["options"]
            if sorted(by_slot) != [o["slot"] for o in opts] or q["answer_slot"] not in by_slot:
                raise DocxParserInternalError("candidates_option_slots")
            qitem = {"schema_version": "2.1", "kind": "reading_question", "synthetic": synthetic,
                     "question_id": qe["item_id"], "passage_id": pe["item_id"],
                     "question_type": q["item"]["question_type"], "stem": q["item"]["stem"],
                     "options": [{"option_id": by_slot[o["slot"]], "label": o["label"], "text": o["text"]}
                                 for o in opts],
                     "answer": {"option_id": by_slot[q["answer_slot"]], "origin": "answer_key",
                                "status": "review_required"},
                     "review": {"status": "needs_review"}}
            if item_content_fingerprint(qitem) != q["content_fingerprint"]:
                raise DocxParserInternalError("candidates_content_fingerprint")
            qrec = {"schema_version": "2.3", "synthetic": synthetic, "record_type": "reading_question",
                    "item": qitem, "ingest": _ingest(q, doc["source_sha256"], {
                        "answer_state": "present", "answer_source": copy.deepcopy(q["answer_source"])})}
            recs.append((qrec, pitem))
        for rec, passage in recs:
            if validate(rec, passages={passage["passage_id"]: passage} if passage else None):
                raise DocxParserInternalError("candidates_invalid_record")
            out.append(rec)
    return out
