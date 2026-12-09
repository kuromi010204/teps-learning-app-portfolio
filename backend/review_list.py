"""Admin service: review list for one DOCX preview (DOCX_INGESTION_ARCHITECTURE §11, §12 stage 7 "user reviews
the draft list").

`build_review_list(preview)` takes the response of `backend.docx_preview.preview_docx()` and lists only what a
person has to look at:
- every draft group (S2 or S3), with its stage and every reason code exactly as the pipeline gave it;
- every passage or question record of a normal group that is marked `requires_human_review` or has a check
  whose result is not `pass`.
Items carry keys, ordinals, fingerprints and codes only: no passage, stem or option text, so the list can be
shown or logged without source wording. Nothing is dropped, merged or re-ranked; a blocked preview gives an
empty list with its error. Standard library only.
"""

from __future__ import annotations

from collections import Counter

from backend.docx_preview import API as PREVIEW_API

API = "teps-backend-review-list/1"


class ReviewListError(ValueError):
    """The input is not a preview response this module understands. Message = fixed code only."""


def _reason(r: dict) -> str:
    return f"{r['code']}|{r['detail']}"


def _record_flags(rec: dict) -> list[str]:
    flags = ["requires_human_review"] if rec.get("requires_human_review") else []
    flags += [f"{c['check_id']}|{c['category']}|{c['result']}" for c in rec.get("checks", ())
              if c.get("result") != "pass"]
    return flags


def build_review_list(preview: dict) -> dict:
    if not isinstance(preview, dict) or preview.get("api") != PREVIEW_API or \
            preview.get("status") not in ("ok", "blocked"):
        raise ReviewListError("not_a_preview_response")
    if preview["status"] == "blocked":
        return {"api": API, "status": "blocked", "error": dict(preview["error"]), "items": [],
                "counts": {"items": 0, "draft_groups": 0, "record_reviews": 0}, "reasons": {}, "flags": {}}

    items, reasons, flags_seen = [], Counter(), Counter()
    for g in preview["groups"]:
        base = {"group_ordinal": g["group_ordinal"], "directive_class": g["directive_class"],
                "group_fingerprint": g["group_fingerprint"]}
        if g["status"] == "draft":
            rs = [_reason(r) for r in g["draft_reasons"]]
            if not rs or rs[0] != _reason(g["draft"]):
                raise ReviewListError("draft_reasons_inconsistent")
            reasons.update(rs)
            items.append({"kind": "draft_group", **base, "draft_stage": g["draft_stage"], "reasons": rs})
            continue
        records = ([("passage", g["passage"])] if g["passage"] else []) + [("question", q) for q in g["questions"]]
        for kind, rec in records:
            fl = _record_flags(rec)
            if fl:
                flags_seen.update(fl)
                items.append({"kind": "record_review", **base, "record": kind, "item_key": rec["item_key"],
                              "flags": fl})

    drafts = sum(1 for i in items if i["kind"] == "draft_group")
    if drafts != preview["summary"]["draft_groups"]:
        raise ReviewListError("draft_count_mismatch")
    return {"api": API, "status": "ok", "error": None, "items": items,
            "counts": {"items": len(items), "draft_groups": drafts, "record_reviews": len(items) - drafts},
            "reasons": dict(sorted(reasons.items())), "flags": dict(sorted(flags_seen.items()))}
