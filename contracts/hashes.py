"""Content and answer hashes for approval binding (S4 spec rev5.2 §6.6).

SHA-256 over canonical JSON: UTF-8, every string NFC-normalised, sorted keys,
separators `,` `:`, no ASCII escaping.

Projections (slot = 1-based position in the item's `options` array, i.e. option reading order):

| hash                              | projection |
|-----------------------------------|------------|
| content_sha256 vocabulary         | {kind, question_type, context, options: [{slot, label, text}]} |
| content_sha256 reading question   | {kind, question_type, stem_polarity, stem, options: [{slot, label, text}]} |
| content_sha256 reading passage    | {kind, format, title, text} |
| answer_sha256 vocabulary          | {content: <vocabulary projection>, options: [{slot, option_id, label, text}], answer_option_id} |
| answer_sha256 reading             | {content: <question projection>, options: [{slot, option_id, label, text}], answer_option_id,
|                                   |  passage: {passage_id, text}}  (includes the linked passage text) |

Optional fields that are absent (`stem_polarity`, passage `title`) enter the projection as null.
A label change changes both hashes; an `answer.status` change changes neither.
"""

from __future__ import annotations

import hashlib
import json
import unicodedata
from typing import Any

__all__ = ["answer_projection", "answer_sha256", "canonical_json", "content_projection", "content_sha256"]


def _nfc(obj: Any) -> Any:
    if isinstance(obj, str):
        return unicodedata.normalize("NFC", obj)
    if isinstance(obj, dict):
        return {_nfc(k): _nfc(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_nfc(v) for v in obj]
    return obj


def canonical_json(obj: Any) -> bytes:
    """UTF-8, NFC strings, sorted keys, compact separators, no ASCII escaping. NaN/Infinity are refused."""
    return json.dumps(_nfc(obj), sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def _sha(obj: Any) -> str:
    return hashlib.sha256(canonical_json(obj)).hexdigest()


def _options(item: dict, with_ids: bool) -> list[dict]:
    out = []
    for slot, o in enumerate(item.get("options", []), start=1):
        d = {"slot": slot, "label": o.get("label"), "text": o.get("text")}
        if with_ids:
            d["option_id"] = o.get("option_id")
        out.append(d)
    return out


def content_projection(item: dict) -> dict:
    kind = item.get("kind")
    if kind == "vocabulary_question":
        return {"kind": kind, "question_type": item.get("question_type"), "context": item.get("context"),
                "options": _options(item, with_ids=False)}
    if kind == "reading_question":
        return {"kind": kind, "question_type": item.get("question_type"),
                "stem_polarity": item.get("stem_polarity"), "stem": item.get("stem"),
                "options": _options(item, with_ids=False)}
    if kind == "reading_passage":
        return {"kind": kind, "format": item.get("format"), "title": item.get("title"), "text": item.get("text")}
    raise ValueError(f"no content projection for kind {kind!r}")


def content_sha256(item: dict) -> str:
    return _sha(content_projection(item))


def answer_projection(item: dict, passage: dict | None = None) -> dict:
    kind = item.get("kind")
    if kind not in ("vocabulary_question", "reading_question"):
        raise ValueError(f"no answer projection for kind {kind!r}")
    proj = {"content": content_projection(item), "options": _options(item, with_ids=True),
            "answer_option_id": (item.get("answer") or {}).get("option_id")}
    if kind == "reading_question":
        if passage is None:
            raise ValueError("reading answer hash needs the linked passage (its text is part of the projection)")
        if passage.get("kind") != "reading_passage" or passage.get("passage_id") != item.get("passage_id"):
            raise ValueError("passage does not match the question's passage_id")
        proj["passage"] = {"passage_id": passage.get("passage_id"), "text": passage.get("text")}
    return proj


def answer_sha256(item: dict, passage: dict | None = None) -> str:
    return _sha(answer_projection(item, passage))
