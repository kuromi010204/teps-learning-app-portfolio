"""DOCX body walk for the DOCX parser, step S1 (parser specification rev. 4, §4.1, §4.3-§4.8).

`parse_package(pkg)` walks `w:body` of a package returned by `docx_package.open_package` and returns a
`ParsedDocument`: every `w:p` in document order (depth-first, table paragraphs and empty paragraphs included) with
its original text, run spans, paragraph properties, flags and findings, plus the `docnorm/1` fingerprint.

Rules (all fail-closed):
- Only elements on the allow-list (§4.3) are understood. An element in a text position that is not on the list is
  a parser block (A) `unknown_content_element:<local>@<ns8>`; an element in a property position is recorded as a
  property key only (docnorm/1 excludes formatting by design).
- Structures docnorm/1 cannot tokenise (R-3 step 5: drawings, fields, content controls, tracked insertions, note
  references, hidden text, numbering, ...) are parser blocks (A) `u1_structure:<kind>`; they are never passed on.
- Tracked changes (§4.4), breaks (§4.5), hyphens (§4.6) and `w:ind` (§4.3.2) follow the tables of the spec.
- The walk always finishes and collects every (A) reason. If there is one, `DocxBlockError` names the first one in
  document order and lists all of them in `all_codes`; docnorm is NOT called (§4.3.3 rule 1).
- Otherwise the only blocks given to docnorm are `paragraph` and `table`; docnorm is called exactly once, by
  `_docnorm_or_block`, which turns U1-U4 into (B) blocks `docnorm_unresolved:Un` (§4.3.3 rule 3).
- Text is kept exactly as written (§4.1): no NFC, no trimming, no substitution. Offsets are Unicode code points.
  The only text that is dropped is `w:delText` inside `w:del` (R-3 step 3), always with the flag
  `tracked_deletion`.

No group, provenance, census, run document or output file is produced here (later steps S2-S6). Nothing is
written to disk. Exception messages hold fixed codes and paragraph indices only, never document text.
"""

from __future__ import annotations

import hashlib
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass

from contracts import docnorm
from contracts.docnorm import DocnormError, DocnormUnresolved
from pipeline.docx_package import DocxBlockError, DocxPackage, DocxParserInternalError

__all__ = ["PARSER_VERSION", "ParsedDocument", "ParsedParagraph", "parse_package"]

PARSER_VERSION = "docx-parser/1"

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"
XML_NS = "http://www.w3.org/XML/1998/namespace"

ASCII_WS = " \t\n"
_LOCAL_OK = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,63}")


def _w(local: str) -> str:
    return "{%s}%s" % (W, local)


def _split(tag: str) -> tuple[str, str]:
    if tag.startswith("{"):
        uri, local = tag[1:].split("}", 1)
        return uri, local
    return "", tag


# R-3 step 5 structures, decided by the parser itself (§4.3.3 (A)); value = docnorm kind
_U1_TEXT_POSITION = {
    _w("drawing"): "drawing", "{%s}AlternateContent" % MC: "drawing",
    _w("pict"): "pict", _w("object"): "object", _w("txbxContent"): "text_box",
    _w("fldSimple"): "field", _w("fldChar"): "field", _w("instrText"): "field", _w("delInstrText"): "field",
    _w("ins"): "tracked_insertion", _w("sdt"): "content_control",
    _w("footnoteReference"): "note_reference", _w("endnoteReference"): "note_reference",
}
_HIDDEN = {_w("vanish"), _w("specVanish"), _w("webHidden")}
_IGNORED = {_w("bookmarkStart"), _w("bookmarkEnd"), _w("permStart"), _w("permEnd"), _w("proofErr")}
_COMMENT_RANGE = {_w("commentRangeStart"), _w("commentRangeEnd")}
_CONTAINERS = {_w("hyperlink"), _w("smartTag"), _w("customXml")}
_MOVE = {_w("moveFrom"), _w("moveTo"), _w("moveFromRangeStart"), _w("moveFromRangeEnd"),
         _w("moveToRangeStart"), _w("moveToRangeEnd")}
_BR_TYPES = {None: "none", "textWrapping": "text_wrapping", "page": "page", "column": "column"}
_FORMAT_CHANGES = {"sectPrChange", "tblPrChange", "tblGridChange", "trPrChange", "tcPrChange",
                   "numberingChange", "tblPrExChange", "rPrChange", "pPrChange"}
_TABLE_STRUCTURE_CHANGES = {"cellIns", "cellDel", "cellMerge"}
_DRAFT_FLAGS = ("in_table", "sym", "tracked_deletion", "tracked_format_change")
_WARN_FLAGS = {"soft_hyphen": "soft_hyphen", "no_break_hyphen": "no_break_hyphen", "comment": "comment_present"}


def _unknown_code(tag: str) -> tuple[str, str]:
    uri, local = _split(tag)
    loc = local if _LOCAL_OK.fullmatch(local) else "h" + hashlib.sha256(local.encode("utf-8")).hexdigest()[:8]
    ns8 = hashlib.sha256(uri.encode("utf-8")).hexdigest()[:8]
    return "unknown_content_element", f"{loc}@{ns8}"


def _key(tag: str) -> str:
    """Property key: the local name for WordprocessingML elements, `local@ns8` otherwise (no document text)."""
    uri, local = _split(tag)
    loc = local if _LOCAL_OK.fullmatch(local) else "h" + hashlib.sha256(local.encode("utf-8")).hexdigest()[:8]
    return loc if uri == W else f"{loc}@{hashlib.sha256(uri.encode('utf-8')).hexdigest()[:8]}"


def _is_revision_like(local: str) -> bool:
    return (local in ("ins", "del", "moveFrom", "moveTo") or local.endswith(("Change", "Ins", "Del"))
            or "move" in local.lower())


# ---------------------------------------------------------------------------------------------- result types

@dataclass(frozen=True)
class ParsedParagraph:
    index: int
    container: tuple[str, ...]
    raw_text: str
    runs: tuple[dict, ...]             # {"run_index": int, "span": [start, end)}
    props: dict                        # {"first_line_indent": int|None, "ppr_keys": [...], "rpr_keys": [[...], ...]}
    flags: tuple[str, ...]

    def to_dict(self) -> dict:
        return {"index": self.index, "container": list(self.container), "raw_text": self.raw_text,
                "runs": [dict(r, span=list(r["span"])) for r in self.runs],
                "props": {"first_line_indent": self.props["first_line_indent"],
                          "ppr_keys": list(self.props["ppr_keys"]),
                          "rpr_keys": [list(k) for k in self.props["rpr_keys"]]},
                "flags": list(self.flags)}


@dataclass(frozen=True)
class ParsedDocument:
    parser_version: str
    source_sha256: str
    byte_size: int
    main_part_name: str
    paragraph_count: int
    paragraphs: tuple[ParsedParagraph, ...]
    blocks: tuple[dict, ...]
    document_fingerprint: str
    docnorm_census: dict
    findings: tuple[dict, ...]          # {"code", "severity": info|warn|draft_flag, "paragraph_index": int|None}

    def to_dict(self) -> dict:
        return {"parser_version": self.parser_version, "source_sha256": self.source_sha256,
                "byte_size": self.byte_size, "main_part_name": self.main_part_name,
                "paragraph_count": self.paragraph_count,
                "paragraphs": [p.to_dict() for p in self.paragraphs],
                "blocks": [dict(b) for b in self.blocks],
                "document_fingerprint": self.document_fingerprint,
                "docnorm_census": dict(self.docnorm_census),
                "findings": [dict(f) for f in self.findings]}


# --------------------------------------------------------------------------------------------------- the walk

class _Para:
    def __init__(self, index: int, container: tuple[str, ...]):
        self.index = index
        self.container = container
        self.text: list[str] = []
        self.length = 0
        self.runs: list[dict] = []
        self.run_texts: list[str] = []
        self.rpr_keys: list[list[str]] = []
        self.ppr_keys: set[str] = set()
        self.first_line_indent: int | None = None
        self.flags: set[str] = set()
        self.breaks: set[str] = set()
        self.has_ppr = False

    def add(self, s: str) -> None:
        self.text.append(s)
        self.length += len(s)

    @property
    def raw(self) -> str:
        return "".join(self.text)


class _Walk:
    def __init__(self) -> None:
        self.paras: list[_Para] = []
        self.reasons: list[tuple[str, str, int | None]] = []
        self.findings: list[dict] = []
        self._seen_findings: set[tuple] = set()
        self.blocks: list[dict] = []
        self.table_counter = 0

    # -- bookkeeping
    def block(self, code: str, detail: str | None, para: _Para | None = None) -> None:
        self.reasons.append((code, detail, para.index if para is not None else None))

    def finding(self, code: str, severity: str, para: _Para | None) -> None:
        key = (code, severity, para.index if para is not None else None)
        if key not in self._seen_findings:
            self._seen_findings.add(key)
            self.findings.append({"code": code, "severity": severity, "paragraph_index": key[2]})

    def unknown(self, el: ET.Element, para: _Para | None = None) -> None:
        self.block(*_unknown_code(el.tag), para)

    def text_node_check(self, el: ET.Element, para: _Para | None) -> None:
        """Non-whitespace character data directly inside a text-position element would otherwise be lost."""
        for s in (el.text, *(c.tail for c in el)):
            if s and s.strip(ASCII_WS):
                self.block("unknown_content_element", "text_node", para)
                return

    # -- document level
    def document(self, root: ET.Element) -> None:
        if root.tag != _w("document"):
            self.unknown(root)
            return
        bodies = [c for c in root if c.tag == _w("body")]
        for c in root:
            if c.tag != _w("body"):
                self.unknown(c)
        if len(bodies) != 1:
            self.block("unknown_content_element", "body_count")
            return
        self.text_node_check(root, None)
        self.body_children(bodies[0])

    def body_children(self, parent: ET.Element) -> None:
        self.text_node_check(parent, None)
        for el in parent:
            t = el.tag
            if t == _w("p"):
                p = self.paragraph(el, ("body",))
                self.blocks.append({"kind": "paragraph",
                                    "runs": [{"text": s} for s in p.run_texts],
                                    "first_line_indent": p.first_line_indent})
            elif t == _w("tbl"):
                shape = self.table(el, ("body",))
                if shape is not None:
                    self.blocks.append({"kind": "table", "rows": shape[0], "cols": shape[1]})
            elif t == _w("sectPr"):
                self.properties(el, None, context="sectPr")
            elif t in _IGNORED:
                pass
            elif t in _COMMENT_RANGE:
                self.finding("comment_present", "warn", None)
            elif t == _w("customXml"):
                self.finding("container:customxml", "info", None)
                self.body_children(el)
            elif t in _U1_TEXT_POSITION:
                self.block("u1_structure", _U1_TEXT_POSITION[t])
            elif t in _MOVE:
                self.block("tracked_move", None)
            elif t == _w("del"):
                self.block("malformed_revision", None)
            else:
                self.unknown(el)

    # -- tables (§4.3.1)
    def table(self, tbl: ET.Element, container: tuple[str, ...]) -> tuple[int, int] | None:
        """Returns (rows, cols) for the docnorm table block, or None when the shape is refused."""
        t = self.table_counter
        self.table_counter += 1
        self.text_node_check(tbl, None)
        first_para = len(self.paras)
        counts: list[int] = []
        fmt_change = False
        for el in tbl:
            if el.tag in (_w("tblPr"), _w("tblGrid")):
                fmt_change |= self.properties(el, None, context="table")
            elif el.tag == _w("tr"):
                r = len(counts)
                self.text_node_check(el, None)
                n = 0
                for c in el:
                    if c.tag == _w("trPr"):
                        fmt_change |= self.properties(c, None, context="table")
                    elif c.tag == _w("tc"):
                        fmt_change |= self.cell(c, (*container, f"tbl:{t}", f"tr:{r}", f"tc:{n}"))
                        n += 1
                    elif c.tag in _U1_TEXT_POSITION:
                        self.block("u1_structure", _U1_TEXT_POSITION[c.tag])
                    else:
                        self.unknown(c)
                counts.append(n)
            elif el.tag in _U1_TEXT_POSITION:
                self.block("u1_structure", _U1_TEXT_POSITION[el.tag])
            else:
                self.unknown(el)
        # table-level format revisions are attributed to the table's paragraphs (the table group is a draft anyway)
        if fmt_change:
            for p in self.paras[first_para:]:
                p.flags.add("tracked_format_change")
        if not counts or any(n < 1 for n in counts) or len(set(counts)) != 1:
            self.block("unsupported_table_shape", None)
            return None
        return len(counts), counts[0]

    def cell(self, tc: ET.Element, container: tuple[str, ...]) -> bool:
        """Returns True when the cell properties hold a format revision."""
        self.text_node_check(tc, None)
        fmt_change = False
        for el in tc:
            if el.tag == _w("tcPr"):
                fmt_change |= self.properties(el, None, context="table")
            elif el.tag == _w("p"):
                self.paragraph(el, container, in_table=True)
            elif el.tag == _w("tbl"):
                self.table(el, container)
            elif el.tag in _U1_TEXT_POSITION:
                self.block("u1_structure", _U1_TEXT_POSITION[el.tag])
            else:
                self.unknown(el)
        return fmt_change

    # -- paragraphs
    def paragraph(self, p_el: ET.Element, container: tuple[str, ...], in_table: bool = False) -> _Para:
        p = _Para(len(self.paras), container)
        self.paras.append(p)
        if in_table:
            p.flags.add("in_table")
        self.inline_children(p_el, p, allow_ppr=True)
        raw = p.raw
        if raw.strip(ASCII_WS) == "":
            p.flags.add("empty")
            if p.breaks:
                self.finding("line_break_in_empty_paragraph", "info", p)
        else:
            for b in p.breaks:
                p.flags.add(f"line_break:{b}")
        lead = raw[:len(raw) - len(raw.lstrip(ASCII_WS))]
        if "\t" in lead:
            p.flags.add("lead_tab")
        for f in sorted(p.flags):
            if f in _DRAFT_FLAGS or f.startswith("line_break:"):
                self.finding(f, "draft_flag", p)
            elif f in _WARN_FLAGS:
                self.finding(_WARN_FLAGS[f], "warn", p)
        return p

    def inline_children(self, parent: ET.Element, p: _Para, *, allow_ppr: bool) -> None:
        """Children of `w:p` and of the containers `w:hyperlink`, `w:smartTag`, `w:customXml`."""
        self.text_node_check(parent, p)
        for el in parent:
            t = el.tag
            if t == _w("pPr"):
                if not allow_ppr or p.has_ppr:
                    self.unknown(el, p)                 # a second pPr, or pPr inside a container
                else:
                    p.has_ppr = True
                    self.paragraph_properties(el, p)
            elif t == _w("r"):
                self.run(el, p)
            elif t in _CONTAINERS:
                self.finding(f"container:{_split(t)[1].lower()}", "info", p)
                self.inline_children(el, p, allow_ppr=False)
            elif t in _IGNORED:
                pass
            elif t in _COMMENT_RANGE:
                p.flags.add("comment")
            elif t in _U1_TEXT_POSITION:
                self.block("u1_structure", _U1_TEXT_POSITION[t], p)
            elif t == _w("del"):
                self.deletion(el, p)
            elif t in _MOVE:
                self.block("tracked_move", None, p)
            else:
                self.unknown(el, p)

    def deletion(self, del_el: ET.Element, p: _Para) -> None:
        """§4.4: w:delText inside w:del is excluded from the text; the paragraph is flagged tracked_deletion."""
        p.flags.add("tracked_deletion")
        self.text_node_check(del_el, p)
        for r in del_el:
            if r.tag != _w("r"):
                if r.tag in _U1_TEXT_POSITION:
                    self.block("u1_structure", _U1_TEXT_POSITION[r.tag], p)
                else:
                    self.unknown(r, p)
                continue
            self.text_node_check(r, p)
            seen_rpr = False
            for c in r:
                if c.tag == _w("rPr") and not seen_rpr:
                    seen_rpr = True
                    self.run_properties(c, p, [])
                elif c.tag == _w("delText"):
                    pass                                    # deleted text: excluded (R-3 step 3)
                elif c.tag in _U1_TEXT_POSITION:            # w:delInstrText → field
                    self.block("u1_structure", _U1_TEXT_POSITION[c.tag], p)
                elif c.tag == _w("t"):
                    self.block("malformed_revision", None, p)
                else:                                       # other content inside a deleted run: not defined
                    self.block("malformed_revision", None, p)

    def run(self, r: ET.Element, p: _Para) -> None:
        start = p.length
        keys: list[str] = []
        parts: list[str] = []
        seen_rpr = False
        self.text_node_check(r, p)

        def add(s: str) -> None:
            parts.append(s)
            p.add(s)

        for el in r:
            t = el.tag
            if t == _w("rPr"):
                if seen_rpr:
                    self.unknown(el, p)
                else:
                    seen_rpr = True
                    self.run_properties(el, p, keys)
            elif t == _w("t"):
                if len(el):
                    self.unknown(el[0], p)
                add(el.text or "")
            elif t == _w("tab"):
                add("\t")
            elif t == _w("br"):
                attrs = dict(el.attrib)
                typ = attrs.pop(_w("type"), None)
                attrs.pop(_w("clear"), None)
                if attrs:
                    self.block("unsupported_break_attribute", None, p)
                elif typ not in _BR_TYPES:
                    self.block("unsupported_break_type", None, p)
                else:
                    p.breaks.add(_BR_TYPES[typ])
                    add("\n")
            elif t == _w("cr"):
                if el.attrib:
                    self.block("unsupported_break_attribute", None, p)
                else:
                    p.breaks.add("cr")
                    add("\n")
            elif t == _w("noBreakHyphen"):
                p.flags.add("no_break_hyphen")
                add("‑")
            elif t == _w("softHyphen"):
                p.flags.add("soft_hyphen")
                add("­")
            elif t == _w("sym"):
                p.flags.add("sym")
                add("⟦sym:%s:%s⟧" % (el.get(_w("font"), ""), el.get(_w("char"), "")))
            elif t == _w("delText"):
                self.block("malformed_revision", None, p)     # deleted text outside w:del
            elif t == _w("lastRenderedPageBreak"):
                p.flags.add("rendered_break")
                self.finding("rendered_break", "info", p)
            elif t == _w("commentReference"):
                p.flags.add("comment")
            elif t in _U1_TEXT_POSITION:
                self.block("u1_structure", _U1_TEXT_POSITION[t], p)
            else:
                self.unknown(el, p)
        p.runs.append({"run_index": len(p.runs), "span": (start, p.length)})
        p.run_texts.append("".join(parts))
        p.rpr_keys.append(sorted(set(keys)))

    # -- property positions (§4.3.2, §4.4)
    def paragraph_properties(self, ppr: ET.Element, p: _Para) -> None:
        for el in ppr:
            uri, local = _split(el.tag)
            p.ppr_keys.add(_key(el.tag))
            if uri != W:
                self.finding(f"property_element:{_key(el.tag)}", "info", p)
            if el.tag == _w("ind"):
                for a in el.attrib:
                    p.ppr_keys.add(f"ind/@{_key(a)}")
                fl = self.indent(el, p)
                if fl is not None:
                    p.first_line_indent = fl
            elif el.tag == _w("numPr"):
                self.block("u1_structure", "numbering", p)
            elif el.tag == _w("rPr"):                       # paragraph-mark run properties
                for c in el:
                    if c.tag in (_w("ins"), _w("del")):
                        self.block("tracked_paragraph_mark", None, p)
                    elif c.tag in (_w("moveFrom"), _w("moveTo")):
                        self.block("tracked_move", None, p)
                self.run_properties(el, p, [], mark=True)
            elif el.tag == _w("pPrChange"):
                p.flags.add("tracked_format_change")
                self.old_paragraph_properties(el, p)
            elif el.tag == _w("sectPr"):
                self.properties(el, p, context="sectPr")
            elif _is_revision_like(local):
                self.revision_in_properties(el, p, context="pPr")
            else:
                self.nested_revisions(el, p)

    def old_paragraph_properties(self, change: ET.Element, p: _Para) -> None:
        """§4.4: the old properties inside w:pPrChange must not hold numbering or an unsupported indent form."""
        for el in change.iter():
            if el.tag == _w("numPr"):
                self.block("u1_structure", "numbering", p)
            elif el.tag == _w("ind"):
                self.indent(el, p)

    def indent(self, ind: ET.Element, p: _Para) -> int | None:
        if any(a in ind.attrib for a in (_w("firstLineChars"), _w("hanging"), _w("hangingChars"))):
            self.block("indent_variant", None, p)
            return None
        v = ind.get(_w("firstLine"))
        if v is None:
            return None
        if not re.fullmatch(r"[0-9]{1,9}", v):
            self.block("invalid_indent", None, p)
            return None
        return int(v)

    def run_properties(self, rpr: ET.Element, p: _Para, keys: list[str], mark: bool = False) -> None:
        for el in rpr:
            uri, local = _split(el.tag)
            keys.append(_key(el.tag))
            if uri != W:
                self.finding(f"property_element:{_key(el.tag)}", "info", p)
            if el.tag in _HIDDEN:
                self.block("u1_structure", "hidden_text", p)
            elif el.tag == _w("rPrChange"):
                p.flags.add("tracked_format_change")
            elif mark and el.tag in (_w("ins"), _w("del"), _w("moveFrom"), _w("moveTo")):
                pass                                        # handled by paragraph_properties
            elif _is_revision_like(local):
                self.revision_in_properties(el, p, context="rPr")
            else:
                self.nested_revisions(el, p)
        if mark:
            p.ppr_keys.update(f"rPr/{k}" for k in keys)

    def properties(self, el: ET.Element, p: _Para | None, *, context: str) -> bool:
        """sectPr / table properties: only revision markers matter (§4.4); everything else is formatting.
        Returns True when a format revision was found in a table context (the caller attributes it)."""
        found = False
        for c in el.iter():
            if c is el:
                continue
            uri, local = _split(c.tag)
            if uri != W:
                continue
            if local in _TABLE_STRUCTURE_CHANGES:
                self.block("tracked_table_structure", None, p)
            elif context == "table" and local in ("ins", "del"):
                self.block("tracked_table_structure", None, p)       # row insertion / deletion (w:trPr)
            elif local in _FORMAT_CHANGES:
                if context == "table":
                    found = True
                elif p is not None:
                    p.flags.add("tracked_format_change")
                else:                                       # body-level sectPr: no paragraph; S2 decides
                    self.finding("tracked_format_change", "draft_flag", None)
            elif _is_revision_like(local):
                self.unknown(c, p)
        return found

    def nested_revisions(self, el: ET.Element, p: _Para) -> None:
        """Revision markers below an ordinary property element are not formatting: same rules as §4.4."""
        for d in el.iter():
            if d is el:
                continue
            uri, local = _split(d.tag)
            if uri == W and _is_revision_like(local):
                self.revision_in_properties(d, p, context="nested")

    def revision_in_properties(self, el: ET.Element, p: _Para, *, context: str) -> None:
        _uri, local = _split(el.tag)
        if local in _FORMAT_CHANGES:
            p.flags.add("tracked_format_change")
        else:
            self.unknown(el, p)                             # other *Change / *Ins / *Del / *Move* elements


# --------------------------------------------------------------------------------------------- docnorm call

def _docnorm_or_block(blocks: list[dict]) -> dict:
    """The single place that calls docnorm (§4.3.3 rule 3). U1-U4 → (B) block `docnorm_unresolved:Un`;
    any other docnorm error means the parser built a bad block → internal error. The original message (which
    may quote positions) is never copied."""
    try:
        return docnorm.normalize({"blocks": blocks})
    except DocnormUnresolved as e:
        found = re.findall(r"\((U[1-4])\)", str(e))
        if not found:
            raise DocxParserInternalError("docnorm_unparsed") from None
        raise DocxBlockError("docnorm_unresolved", found[-1]) from None
    except DocnormError:
        raise DocxParserInternalError("docnorm_error") from None


def parse_package(pkg: DocxPackage) -> ParsedDocument:
    """S1 walk (§4.3-§4.8). Raises `DocxBlockError` (A: parser block, docnorm not called; B: docnorm U1-U4) or
    `DocxParserInternalError`."""
    walk = _Walk()
    walk.document(pkg.document_root)
    if not walk.paras and not walk.reasons:
        walk.block("no_paragraphs", None)
    if walk.reasons:
        codes = [c if d is None else f"{c}:{d}" for c, d, _ in walk.reasons]
        code, detail, idx = walk.reasons[0]
        raise DocxBlockError(code, detail, paragraph_index=idx, all_codes=tuple(sorted(set(codes))))
    kinds = {b["kind"] for b in walk.blocks}
    if not kinds <= {"paragraph", "table"}:                 # §4.3.3 rule 2 (defensive)
        raise DocxParserInternalError("unsafe_block_kind")
    result = _docnorm_or_block(walk.blocks)
    paragraphs = tuple(
        ParsedParagraph(index=p.index, container=p.container, raw_text=p.raw,
                        runs=tuple({"run_index": r["run_index"], "span": tuple(r["span"])} for r in p.runs),
                        props={"first_line_indent": p.first_line_indent, "ppr_keys": sorted(p.ppr_keys),
                               "rpr_keys": [list(k) for k in p.rpr_keys]},
                        flags=tuple(sorted(p.flags)))
        for p in walk.paras)
    return ParsedDocument(parser_version=PARSER_VERSION, source_sha256=pkg.source_sha256,
                          byte_size=pkg.byte_size, main_part_name=pkg.main_part_name,
                          paragraph_count=len(paragraphs), paragraphs=paragraphs,
                          blocks=tuple(walk.blocks), document_fingerprint=result["document_fingerprint"],
                          docnorm_census=result["census"], findings=tuple(walk.findings))
