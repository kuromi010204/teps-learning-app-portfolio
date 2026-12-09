"""`docnorm/1`: normalized document identity (Staging Schema 2.3 design, review R-2 / R-3).

This module is the *normalization primitive* only. It works on a source-neutral structural representation of a
document; reading a .docx file (R-3 steps 1-3: package, body walk, run text) is the DOCX parser's job and is not
part of this module.

Input (one document, or one group of blocks for a group-level fingerprint):

    {"blocks": [block, ...], "metadata": {...}}      # "metadata" (package, docProps, ...) is accepted and ignored
    paragraph block: {"kind": "paragraph", "runs": [{"text": str, "format": {...}}, ...],
                      "first_line_indent": int | None, "format": {...}}
        run "text" is already converted per R-3 step 3 (w:tab -> U+0009, w:br/w:cr -> U+000A, w:noBreakHyphen ->
        U+2011, w:softHyphen -> U+00AD, w:sym -> placeholder, w:delText excluded); "format" (rPr / pPr) is ignored
    table block:     {"kind": "table", "rows": int, "cols": int}

Algorithm (R-3 steps 3-7):
    text = NFC(concatenated run text); run boundaries and formatting are ignored;
    lead / trail = leading / trailing whitespace (U+0020, U+0009, U+000A); body = text without them;
    empty body -> skipped (counted in the census);
    option-shaped = body starts with "(a)".."(d)";
    marker = option-shaped and (U+0009 in lead or first_line_indent present and non-zero);
    non-option paragraph: a Tab in the lead -> anomaly flag "tab"; first_line_indent non-zero -> flag "indent";
    record = [body, marker] or [body, marker, {"x": [flag]}];
    table -> ["⟦tbl⟧", rows, cols];
    fingerprint = sha256(canonical_json({"v": "docnorm/1", "p": records})).

Cases the written specification does not determine are refused with `DocnormUnresolved` instead of being given
an invented meaning (no fingerprint is produced for such a document):
    U1  structural tokens other than tables: R-3 names the token "⟦<qname>⟧" (qualified name) but shows tables as
        "⟦tbl⟧" (local name), so the token text for drawings, fields, content controls, ... is not fixed;
    U2  a non-option paragraph with both a Tab and a first-line indent: the order of the two flags is not fixed;
    U3  a non-option paragraph with a Tab outside its lead: R-3 reads either "any Tab" or "a Tab in the lead",
        which give different fingerprints;
    U4  non-ASCII whitespace (e.g. U+00A0, U+2003) at the start or end of a paragraph: whether it is part of the
        lead / trail ("whitespace") is not fixed.
The verified Weekly TEPS file hits none of these (mapping document §3: no tables, objects, fields or numbering;
Tabs and indents only on option paragraphs; no U+00A0). The census lists the run-format keys seen on option
paragraphs; the R-3 "warn" against the verified file's set is not implemented because that set is not specified.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata

from contracts.hashes import canonical_json

__all__ = ["NORMALIZATION", "DocnormError", "DocnormUnresolved", "document_fingerprint", "normalize"]

NORMALIZATION = "docnorm/1"
_ASCII_WS = " \t\n"
_OPTION = re.compile(r"\([a-d]\)")
_TABLE_TOKEN = "⟦tbl⟧"
# structures R-3 step 5 names, whose token text is not fixed (U1)
_UNRESOLVED_STRUCTURES = {"drawing", "pict", "object", "text_box", "field", "tracked_insertion", "content_control",
                          "note_reference", "hidden_text", "numbering"}


class DocnormError(ValueError):
    """The input is not a valid structural representation."""


class DocnormUnresolved(DocnormError):
    """The input reaches a case docnorm/1 does not determine (U1-U4); no fingerprint is produced."""


def _int(v, name: str, *, minimum: int) -> int:
    if not isinstance(v, int) or isinstance(v, bool) or v < minimum:
        raise DocnormError(f"{name} must be an integer >= {minimum}, got {v!r}")
    return v


def _paragraph(block: dict, n: int, census: dict):
    extra = set(block) - {"kind", "runs", "first_line_indent", "format"}
    if extra:
        raise DocnormError(f"block {n}: unknown paragraph keys {sorted(extra)}")
    runs = block.get("runs")
    if not isinstance(runs, list):
        raise DocnormError(f"block {n}: runs must be a list")
    parts = []
    for r in runs:
        if not isinstance(r, dict) or not isinstance(r.get("text"), str) or set(r) - {"text", "format"}:
            raise DocnormError(f"block {n}: a run is {{'text': str, 'format': optional}}")
        parts.append(r["text"])
    indent = block.get("first_line_indent")
    if indent is not None:
        _int(indent, f"block {n}: first_line_indent", minimum=0)
    text = unicodedata.normalize("NFC", "".join(parts))
    body = text.strip(_ASCII_WS)
    lead = text[:len(text) - len(text.lstrip(_ASCII_WS))]
    census["paragraphs"] += 1
    if body and (body[0].isspace() or body[-1].isspace()):
        raise DocnormUnresolved(f"block {n}: non-ASCII whitespace at the paragraph edge (U4)")
    if not body:
        census["empty_paragraphs"] += 1
        return None
    indented = bool(indent)
    if _OPTION.match(body):
        marker = "\t" in lead or indented
        census["markers"] += marker
        for r in runs:
            census["option_run_format_keys"].update((r.get("format") or {}).keys())
        return [body, marker]
    tab_in_lead = "\t" in lead
    if "\t" in text[len(lead):]:
        raise DocnormUnresolved(f"block {n}: Tab outside the lead of a non-option paragraph (U3)")
    if tab_in_lead and indented:
        raise DocnormUnresolved(f"block {n}: Tab and first-line indent on a non-option paragraph (U2)")
    if tab_in_lead or indented:
        census["anomalies"] += 1
        return [body, False, {"x": ["tab" if tab_in_lead else "indent"]}]
    return [body, False]


def normalize(document: dict, *, version: str = NORMALIZATION) -> dict:
    """{"normalization", "document_fingerprint", "records", "census"} for a structural representation.
    Deterministic: the same blocks give the same fingerprint whatever the metadata, run split or formatting."""
    if version != NORMALIZATION:
        raise DocnormError(f"unsupported normalization {version!r} (this module implements {NORMALIZATION})")
    if not isinstance(document, dict) or set(document) - {"blocks", "metadata"} or not isinstance(
            document.get("blocks"), list):
        raise DocnormError("document must be {'blocks': [...], 'metadata': optional}")
    census = {"paragraphs": 0, "empty_paragraphs": 0, "records": 0, "markers": 0, "anomalies": 0, "tables": 0,
              "option_run_format_keys": set()}
    records: list = []
    for n, block in enumerate(document["blocks"]):
        kind = block.get("kind") if isinstance(block, dict) else None
        if kind == "paragraph":
            rec = _paragraph(block, n, census)
            if rec is not None:
                records.append(rec)
        elif kind == "table":
            if set(block) != {"kind", "rows", "cols"}:
                raise DocnormError(f"block {n}: a table block is {{'kind', 'rows', 'cols'}}")
            records.append([_TABLE_TOKEN, _int(block["rows"], f"block {n}: rows", minimum=1),
                            _int(block["cols"], f"block {n}: cols", minimum=1)])
            census["tables"] += 1
        elif kind in _UNRESOLVED_STRUCTURES:
            raise DocnormUnresolved(f"block {n}: token text for structure {kind!r} is not fixed by docnorm/1 (U1)")
        else:
            raise DocnormError(f"block {n}: unknown block kind {kind!r}")
    census["records"] = len(records)
    census["option_run_format_keys"] = sorted(census["option_run_format_keys"])
    fp = hashlib.sha256(canonical_json({"v": NORMALIZATION, "p": records})).hexdigest()
    return {"normalization": NORMALIZATION, "document_fingerprint": fp, "records": records, "census": census}


def document_fingerprint(document: dict) -> str:
    """The docnorm/1 fingerprint (hex SHA-256) of a document, or of one group's blocks."""
    return normalize(document)["document_fingerprint"]
