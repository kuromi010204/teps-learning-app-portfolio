"""DOCX parser S1: body walk, flags and the docnorm connection (parser specification rev. 4, §4.1, §4.3-§4.8).

Synthetic packages only (tests/docx_synth.py); every text is invented. The docnorm call is counted with a
monkeypatched `contracts.docnorm.normalize` to prove that parser blocks (A) never reach docnorm (§4.3.3).
"""

from __future__ import annotations

import os
import traceback
import unicodedata
from pathlib import Path

import pytest

import contracts.docnorm as docnorm_mod
import pipeline.docx_parser as parser_mod
from contracts.docnorm import document_fingerprint
from contracts.hashes import canonical_json
from pipeline.docx_package import DocxBlockError, DocxParserInternalError, open_package
from pipeline.docx_parser import PARSER_VERSION, parse_package
from pipeline.s4_staging import provenance_problems
from tests import docx_synth as S

CANARY = "CanaryPhraseQx"
REPO = Path(__file__).resolve().parents[1]
NS8_X = __import__("hashlib").sha256(S.X_NS.encode()).hexdigest()[:8]
M_NS = "http://schemas.openxmlformats.org/officeDocument/2006/math"


@pytest.fixture
def calls(monkeypatch):
    """Counts docnorm.normalize calls."""
    seen = []
    real = docnorm_mod.normalize

    def spy(document, *a, **k):
        seen.append(document)
        return real(document, *a, **k)

    monkeypatch.setattr(docnorm_mod, "normalize", spy)
    return seen


_counter = [0]


def _parse(tmp_path, body: str, **pkg_kw):
    _counter[0] += 1
    path = S.write(tmp_path, S.package(S.document(body), **pkg_kw), f"in{_counter[0]}.docx")
    return parse_package(open_package(path))


def _block(tmp_path, body: str) -> DocxBlockError:
    with pytest.raises(DocxBlockError) as ei:
        _parse(tmp_path, body)
    _assert_clean(ei.value, tmp_path)
    return ei.value


def _assert_clean(exc: BaseException, tmp_path=None) -> None:
    text = str(exc) + repr(exc) + "".join(traceback.format_exception(exc))
    assert CANARY not in text
    if tmp_path is not None:
        assert str(tmp_path) not in text


def _fp_hand(paragraph_texts, tables=()) -> str:
    """Hand-built docnorm blocks for comparison (paragraph texts in body order, tables as (rows, cols))."""
    blocks = [{"kind": "paragraph", "runs": [{"text": t}], "first_line_indent": None} for t in paragraph_texts]
    for pos, rows, cols in tables:
        blocks.insert(pos, {"kind": "table", "rows": rows, "cols": cols})
    return document_fingerprint({"blocks": blocks})


def _snapshot(*roots: Path) -> dict:
    snap = {}
    for root in roots:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in ("__pycache__", ".pytest_cache", ".git")]
            for f in filenames:
                st = (Path(dirpath) / f).stat()
                snap[str(Path(dirpath) / f)] = (st.st_size, st.st_mtime_ns)
    return snap


# --------------------------------------------------------------------------------------------- T-PW / T-RT

def test_paragraph_indexing_tables_and_empty_paragraphs(tmp_path, calls):
    inner = S.tbl([[[S.p("Inner cell text.")]]])
    body = (S.p("First invented line.") + S.p() + S.p("   ") +
            S.tbl([[[S.p("Cell zero zero.")], [S.p("Cell zero one."), inner]],
                   [[S.p("Cell one zero.")], [S.p("Cell one one.")]]]) +
            S.p("Last invented line."))
    doc = _parse(tmp_path, body)
    assert len(calls) == 1
    assert doc.parser_version == PARSER_VERSION == "docx-parser/1"
    assert doc.paragraph_count == len(doc.paragraphs) == 9
    assert [p.index for p in doc.paragraphs] == list(range(9))
    texts = [p.raw_text for p in doc.paragraphs]
    assert texts == ["First invented line.", "", "   ", "Cell zero zero.", "Cell zero one.", "Inner cell text.",
                     "Cell one zero.", "Cell one one.", "Last invented line."]
    c = [p.container for p in doc.paragraphs]
    assert c[0] == ("body",)
    assert c[3] == ("body", "tbl:0", "tr:0", "tc:0")
    assert c[5] == ("body", "tbl:0", "tr:0", "tc:1", "tbl:1", "tr:0", "tc:0")
    assert c[7] == ("body", "tbl:0", "tr:1", "tc:1")
    assert "empty" in doc.paragraphs[1].flags and "empty" in doc.paragraphs[2].flags
    assert all("in_table" in doc.paragraphs[i].flags for i in range(3, 8))
    assert [b["kind"] for b in doc.blocks] == ["paragraph", "paragraph", "paragraph", "table", "paragraph"]
    assert doc.blocks[3] == {"kind": "table", "rows": 2, "cols": 2}
    # sectPr carries no index; table paragraphs are not docnorm paragraph blocks
    assert doc.document_fingerprint == _fp_hand(["First invented line.", "", "   ", "Last invented line."],
                                                [(3, 2, 2)])


def test_containers_contribute_their_text(tmp_path):
    body = (S.p(S.r("Before "), f"<w:hyperlink>{S.r('linked')}</w:hyperlink>",
                f"<w:smartTag>{S.r(' tagged')}</w:smartTag>", f"<w:customXml>{S.r(' custom')}</w:customXml>") +
            f"<w:customXml>{S.p('Inside a block container.')}</w:customXml>")
    doc = _parse(tmp_path, body)
    assert [p.raw_text for p in doc.paragraphs] == ["Before linked tagged custom", "Inside a block container."]
    codes = {(f["code"], f["severity"]) for f in doc.findings}
    assert {("container:hyperlink", "info"), ("container:smarttag", "info"), ("container:customxml", "info")} <= codes


def test_run_split_does_not_change_text_or_fingerprint(tmp_path):
    one = _parse(tmp_path, S.p("Seven invented words share this line."))
    pieces = ["Sev", "en in", "vented", " ", "words ", "sha", "re thi", "s lin", "e."]
    nine = _parse(tmp_path, S.p(*pieces))
    assert one.paragraphs[0].raw_text == nine.paragraphs[0].raw_text
    assert one.document_fingerprint == nine.document_fingerprint
    spans = [r["span"] for r in nine.paragraphs[0].runs]
    assert spans[0][0] == 0 and spans[-1][1] == len(nine.paragraphs[0].raw_text)
    assert all(a[1] == b[0] for a, b in zip(spans, spans[1:]))
    assert [nine.paragraphs[0].raw_text[s:e] for s, e in spans] == pieces


def test_offsets_are_code_points_and_spaces_are_kept(tmp_path):
    bold_a = "\U0001D400"
    doc = _parse(tmp_path, S.p(S.r(bold_a + "x"), S.r(S.t("  two  spaces  ", preserve=True)),
                               S.r(S.t(" no preserve ", preserve=False))))
    p = doc.paragraphs[0]
    assert p.raw_text == bold_a + "x" + "  two  spaces  " + " no preserve "
    assert p.runs[0]["span"] == (0, 2)                          # the non-BMP character counts as one
    assert p.runs[1]["span"] == (2, 2 + len("  two  spaces  "))


# ------------------------------------------------------------------------------------------------- T-NF

def _prv_record(text: str, para: int, a: int, b: int) -> dict:
    return {"item": {"kind": "reading_passage", "format": "other", "text": text},
            "ingest": {"source_kind": "docx",
                       "provenance": {"status": "partial",
                                      "fields": {"text": [{"span": [0, len(text)], "src": "para", "para": para,
                                                           "chars": [a, b]}]}}}}


@pytest.mark.parametrize("decomposed, composed", [("Café visit", "Café visit"),
                                                  ("Unit Å mark", "Unit Å mark")])
def test_original_text_kept_and_normalised_only_inside_the_fingerprint(tmp_path, decomposed, composed):
    d = _parse(tmp_path, S.p(decomposed))
    c = _parse(tmp_path, S.p(composed))
    assert d.paragraphs[0].raw_text == decomposed and c.paragraphs[0].raw_text == composed
    assert d.paragraphs[0].raw_text != c.paragraphs[0].raw_text
    if len(decomposed) != len(composed):
        assert len(d.paragraphs[0].raw_text) != len(c.paragraphs[0].raw_text)
    assert d.document_fingerprint == c.document_fingerprint         # docnorm applies NFC internally
    # §4.1 ③: a span cut from the original text with original offsets passes the PRV copy check
    raw = d.paragraphs[0].raw_text
    a, b = 0, len(raw)
    assert provenance_problems(_prv_record(raw[a:b], 0, a, b), paragraphs={0: raw}) == []
    nfc = unicodedata.normalize("NFC", raw)
    if nfc != raw:                                                  # negative control: normalised text is no copy
        assert provenance_problems(_prv_record(nfc, 0, 0, len(nfc)), paragraphs={0: raw})


# ------------------------------------------------------------------------------------------------- T-AL

_X = f"<x:unknownThing>{CANARY}</x:unknownThing>"
_X_CODE = f"unknown_content_element:unknownThing@{NS8_X}"


@pytest.mark.parametrize("where, body", [
    ("body", _X + S.p("Plain line.")),
    ("p", S.p("Plain line.", _X)),
    ("r", S.p(S.r("Plain line.", _X))),
    ("hyperlink", S.p(f"<w:hyperlink>{_X}</w:hyperlink>")),
    ("smartTag", S.p(f"<w:smartTag>{_X}</w:smartTag>")),
    ("customXml_inline", S.p(f"<w:customXml>{_X}</w:customXml>")),
    ("customXml_block", f"<w:customXml>{_X}</w:customXml>" + S.p("Plain line.")),
    ("tbl", S.tbl([[[S.p("Cell.")]]]).replace("<w:tblGrid/>", "<w:tblGrid/>" + _X)),
    ("tr", S.tbl([[[S.p("Cell.")]]]).replace("<w:tr>", "<w:tr>" + _X)),
    ("tc", S.tbl([[[S.p("Cell."), _X]]])),
    ("del", S.p(f"<w:del>{_X}</w:del>")),
])
def test_unknown_elements_in_text_positions_block_before_docnorm(tmp_path, calls, where, body):
    e = _block(tmp_path, body)
    assert e.full_code == _X_CODE
    assert calls == []


@pytest.mark.parametrize("body, code", [
    (S.p(S.r("Line.", "<w:ptab/>")), "unknown_content_element:ptab@"),
    (S.p(f'<m:oMath xmlns:m="{M_NS}"><m:r/></m:oMath>'), "unknown_content_element:oMath@"),
    (S.p(S.r("Line.")).replace("</w:p>", f"{CANARY}</w:p>"), "unknown_content_element:text_node"),
    (S.p(S.r("Line."), ppr="<w:jc w:val=\"left\"/>").replace("<w:p><w:pPr>", "<w:p><w:pPr/><w:pPr>"),
     "unknown_content_element:pPr@"),
])
def test_other_unknown_text_position_cases(tmp_path, calls, body, code):
    e = _block(tmp_path, body)
    assert e.full_code.startswith(code)
    assert calls == []


def test_ignored_markers_only_where_the_allow_list_names_them(tmp_path, calls):
    """bookmark/perm/proofErr are ignored as children of w:body and w:p (§4.3); elsewhere (inside a run, a table
    cell or a deletion) they are not on the allow-list and block."""
    marks = '<w:bookmarkStart w:id="0" w:name="m"/><w:proofErr w:type="spellStart"/><w:bookmarkEnd w:id="0"/>'
    doc = _parse(tmp_path, marks + S.p(marks, "Marked line.", '<w:permStart w:id="1"/><w:permEnd w:id="1"/>'))
    assert doc.paragraphs[0].raw_text == "Marked line."
    for body in (S.p(S.r("Line.", '<w:proofErr w:type="spellStart"/>')),
                 S.tbl([[[S.p("Cell."), '<w:bookmarkStart w:id="0" w:name="m"/>']]]),
                 S.p(f'<w:del><w:proofErr w:type="spellStart"/>{S.r("<w:delText>x</w:delText>")}</w:del>')):
        assert _block(tmp_path, body).full_code.startswith("unknown_content_element:")


def test_unknown_elements_in_property_positions_are_keys_only(tmp_path, calls):
    plain = _parse(tmp_path, S.p(S.r("Formatted line.")))
    marked = _parse(tmp_path, S.p(S.r("Formatted line.", rpr="<x:color/>"), ppr="<x:spacing/>"))
    assert plain.document_fingerprint == marked.document_fingerprint
    p = marked.paragraphs[0]
    assert f"spacing@{NS8_X}" in p.props["ppr_keys"]
    assert p.props["rpr_keys"] == [[f"color@{NS8_X}"]]
    assert {f["severity"] for f in marked.findings if f["code"].startswith("property_element:")} == {"info"}
    assert len(calls) == 2


# ------------------------------------------------------------------------------------------------- T-PRE

_U1_CASES = [
    (S.p(f'<w:fldSimple w:instr="X">{S.r(CANARY)}</w:fldSimple>'), "u1_structure:field"),
    (f"<w:sdt><w:sdtContent>{S.p(CANARY)}</w:sdtContent></w:sdt>", "u1_structure:content_control"),
    (S.p(f"<w:sdt><w:sdtContent>{S.r(CANARY)}</w:sdtContent></w:sdt>"), "u1_structure:content_control"),
    (S.p(S.r("<w:drawing/>")), "u1_structure:drawing"),
    (S.p(S.r("<mc:AlternateContent/>")), "u1_structure:drawing"),
    (S.p(S.r("<w:pict/>")), "u1_structure:pict"),
    (S.p(S.r("<w:object/>")), "u1_structure:object"),
    (S.p(S.r("<w:txbxContent/>")), "u1_structure:text_box"),
    (S.p(S.r('<w:fldChar w:fldCharType="begin"/>')), "u1_structure:field"),
    (S.p(S.r(f"<w:instrText>{CANARY}</w:instrText>")), "u1_structure:field"),
    (S.p(S.r(f"<w:delInstrText>{CANARY}</w:delInstrText>")), "u1_structure:field"),
    (S.p(f"<w:ins>{S.r(CANARY)}</w:ins>"), "u1_structure:tracked_insertion"),
    (S.p(S.r('<w:footnoteReference w:id="1"/>')), "u1_structure:note_reference"),
    (S.p(S.r('<w:endnoteReference w:id="1"/>')), "u1_structure:note_reference"),
    (S.p(S.r(CANARY, rpr="<w:vanish/>")), "u1_structure:hidden_text"),
    (S.p(S.r(CANARY, rpr="<w:specVanish/>")), "u1_structure:hidden_text"),
    (S.p(S.r(CANARY, rpr="<w:webHidden/>")), "u1_structure:hidden_text"),
    (S.p(CANARY, ppr='<w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr>'), "u1_structure:numbering"),
]


@pytest.mark.parametrize("body, code", _U1_CASES)
def test_r3_step5_structures_are_parser_blocks_without_docnorm(tmp_path, calls, body, code):
    e = _block(tmp_path, body)
    assert e.full_code == code
    assert calls == []


def test_first_reason_in_document_order_and_all_codes(tmp_path, calls):
    body = (S.p("Fine line.") + S.p(S.r("<w:drawing/>")) + S.p(S.r(CANARY, rpr="<w:vanish/>")) +
            S.p(S.r('<w:br w:type="invented"/>')) + S.p(S.r("<w:drawing/>")))
    e = _block(tmp_path, body)
    assert e.full_code == "u1_structure:drawing" and e.paragraph_index == 1
    assert e.all_codes == ("u1_structure:drawing", "u1_structure:hidden_text", "unsupported_break_type")
    assert calls == []


def test_no_paragraphs_is_a_block(tmp_path, calls):
    assert _block(tmp_path, "").full_code == "no_paragraphs"
    assert calls == []


def test_document_shape(tmp_path, calls):
    two_bodies = S.document(S.p("A line.")).replace(b"</w:body>", b"</w:body><w:body/>")
    path = S.write(tmp_path, S.package(two_bodies), "two.docx")
    with pytest.raises(DocxBlockError) as ei:
        parse_package(open_package(path))
    assert ei.value.full_code.startswith("unknown_content_element:")
    assert calls == []


# ------------------------------------------------------------------------------------------------- T-TC

def test_tracked_deletion_text_excluded_and_flagged(tmp_path, calls):
    deleted = f"<w:del>{S.r(f'<w:delText>{CANARY} removed </w:delText>')}</w:del>"
    doc = _parse(tmp_path, S.p(S.r("Kept start, "), deleted, S.r("kept end.")))
    accepted = _parse(tmp_path, S.p(S.r("Kept start, "), S.r("kept end.")))
    p = doc.paragraphs[0]
    assert p.raw_text == "Kept start, kept end."
    assert CANARY not in canonical_json(doc.to_dict()).decode()
    assert "tracked_deletion" in p.flags
    assert {"code": "tracked_deletion", "severity": "draft_flag", "paragraph_index": 0} in doc.findings
    assert doc.document_fingerprint == accepted.document_fingerprint
    assert [r["span"] for r in p.runs] == [(0, 12), (12, 21)]          # deleted run has no span
    assert len(calls) == 2


@pytest.mark.parametrize("body, code", [
    (S.p(f"<w:del>{S.r('Not deleted text.')}</w:del>"), "malformed_revision"),
    (S.p(f"<w:del>{S.r('<w:tab/>')}</w:del>"), "malformed_revision"),
    (S.p(S.r(f"<w:delText>{CANARY}</w:delText>")), "malformed_revision"),
    (f"<w:del>{S.p('Block level.')}</w:del>", "malformed_revision"),
    (S.p(f"<w:del>{S.r(f'<w:delInstrText>{CANARY}</w:delInstrText>')}</w:del>"), "u1_structure:field"),
    (S.p(f"<w:moveFrom>{S.r(CANARY)}</w:moveFrom>"), "tracked_move"),
    (S.p(f"<w:moveTo>{S.r(CANARY)}</w:moveTo>"), "tracked_move"),
    (S.p('<w:moveFromRangeStart w:id="1"/>', "Line.", '<w:moveFromRangeEnd w:id="1"/>'), "tracked_move"),
    (S.p('<w:moveToRangeStart w:id="1"/>', "Line.", '<w:moveToRangeEnd w:id="1"/>'), "tracked_move"),
    ('<w:moveToRangeStart w:id="1"/>' + S.p("Line."), "tracked_move"),
    (S.p("Line.", ppr='<w:rPr><w:ins w:id="1"/></w:rPr>'), "tracked_paragraph_mark"),
    (S.p("Line.", ppr='<w:rPr><w:del w:id="1"/></w:rPr>'), "tracked_paragraph_mark"),
    (S.tbl([[[S.p("Cell.")]]]).replace("<w:tcPr/>", '<w:tcPr><w:cellIns w:id="1"/></w:tcPr>'),
     "tracked_table_structure"),
    (S.tbl([[[S.p("Cell.")]]]).replace("<w:tcPr/>", '<w:tcPr><w:cellMerge w:id="1"/></w:tcPr>'),
     "tracked_table_structure"),
    (S.tbl([[[S.p("Cell.")]]]).replace("<w:tr>", '<w:tr><w:trPr><w:ins w:id="1"/></w:trPr>'),
     "tracked_table_structure"),
    (S.p("Line.", '<w:customXmlInsRangeStart w:id="1"/>'), "unknown_content_element:customXmlInsRangeStart@"),
    (S.p(S.r("Line.", rpr='<w:inventedChange w:id="1"/>')), "unknown_content_element:inventedChange@"),
    (S.p("Line.", ppr='<w:pPrChange w:id="1"><w:pPr><w:numPr><w:numId w:val="1"/></w:numPr></w:pPr></w:pPrChange>'),
     "u1_structure:numbering"),
    (S.p("Line.", ppr='<w:pPrChange w:id="1"><w:pPr><w:ind w:hanging="200"/></w:pPr></w:pPrChange>'),
     "indent_variant"),
])
def test_tracked_change_blocks(tmp_path, calls, body, code):
    e = _block(tmp_path, body)
    assert e.full_code.startswith(code)
    assert calls == []


def test_format_change_tracking_flags_without_changing_the_fingerprint(tmp_path):
    plain = _parse(tmp_path, S.p(S.r("Styled words.")) + S.p("Second."))
    tracked = _parse(tmp_path,
                     S.p(S.r("Styled words.", rpr='<w:b/><w:rPrChange w:id="1"><w:rPr/></w:rPrChange>')) +
                     S.p("Second.", ppr='<w:jc w:val="left"/><w:pPrChange w:id="2"><w:pPr/></w:pPrChange>'))
    assert plain.document_fingerprint == tracked.document_fingerprint
    assert all("tracked_format_change" in p.flags for p in tracked.paragraphs)
    assert {(f["code"], f["severity"]) for f in tracked.findings} == {("tracked_format_change", "draft_flag")}


def test_format_change_outside_any_paragraph_and_in_tables(tmp_path):
    body_sect = S.document(S.p("Only line."), sect=False).replace(
        b"</w:body>", b'<w:sectPr><w:sectPrChange w:id="1"><w:sectPr/></w:sectPrChange></w:sectPr></w:body>')
    doc = parse_package(open_package(S.write(tmp_path, S.package(body_sect), "sect.docx")))
    assert {"code": "tracked_format_change", "severity": "draft_flag", "paragraph_index": None} in doc.findings
    table = S.tbl([[[S.p("Cell.")]]], tblpr='<w:tblPrChange w:id="1"><w:tblPr/></w:tblPrChange>')
    tdoc = _parse(tmp_path, S.p("Before.") + table)
    assert "tracked_format_change" in tdoc.paragraphs[1].flags
    assert "tracked_format_change" not in tdoc.paragraphs[0].flags


# ------------------------------------------------------------------------------------------------- T-BR

@pytest.mark.parametrize("br, kind", [("<w:br/>", "none"), ('<w:br w:type="textWrapping"/>', "text_wrapping"),
                                      ('<w:br w:type="page"/>', "page"), ('<w:br w:type="column"/>', "column"),
                                      ("<w:cr/>", "cr"), ('<w:br w:clear="all"/>', "none")])
def test_breaks_are_kept_as_line_feeds(tmp_path, calls, br, kind):
    doc = _parse(tmp_path, S.p(S.r("Upper part"), S.r(br), S.r("lower part")))
    p = doc.paragraphs[0]
    assert p.raw_text == "Upper part\nlower part"
    assert f"line_break:{kind}" in p.flags
    assert {"code": f"line_break:{kind}", "severity": "draft_flag", "paragraph_index": 0} in doc.findings
    assert len(calls) == 1


@pytest.mark.parametrize("br, code", [('<w:br w:type=""/>', "unsupported_break_type"),
                                      ('<w:br w:type="Page"/>', "unsupported_break_type"),
                                      ('<w:br w:type="pageBreak"/>', "unsupported_break_type"),
                                      ('<w:br w:type="inventedKind"/>', "unsupported_break_type"),
                                      ('<w:br w:inventedAttr="1"/>', "unsupported_break_attribute"),
                                      ('<w:cr w:type="page"/>', "unsupported_break_attribute")])
def test_unsupported_breaks_are_parser_blocks(tmp_path, calls, br, code):
    e = _block(tmp_path, S.p(S.r("Upper part"), S.r(br), S.r("lower part")))
    assert e.full_code == code
    assert calls == []


def test_break_in_whitespace_only_paragraph_is_empty(tmp_path):
    doc = _parse(tmp_path, S.p(S.r('<w:br w:type="page"/>')) + S.p("Text line."))
    p = doc.paragraphs[0]
    assert p.raw_text == "\n" and "empty" in p.flags
    assert not any(f.startswith("line_break:") for f in p.flags)
    assert {"code": "line_break_in_empty_paragraph", "severity": "info", "paragraph_index": 0} in doc.findings


def test_break_position_changes_the_fingerprint_rendered_break_does_not(tmp_path):
    joined = _parse(tmp_path, S.p(S.r("Upper part lower part")))
    broken = _parse(tmp_path, S.p(S.r("Upper part"), S.r("<w:br/>"), S.r(" lower part")))
    assert joined.document_fingerprint != broken.document_fingerprint
    rendered = _parse(tmp_path, S.p(S.r("Upper part"), S.r("<w:lastRenderedPageBreak/>"), S.r(" lower part")))
    plain = _parse(tmp_path, S.p(S.r("Upper part"), S.r(" lower part")))
    assert rendered.paragraphs[0].raw_text == plain.paragraphs[0].raw_text == "Upper part lower part"
    assert rendered.document_fingerprint == plain.document_fingerprint
    assert "rendered_break" in rendered.paragraphs[0].flags
    assert {"code": "rendered_break", "severity": "info", "paragraph_index": 0} in rendered.findings


# ------------------------------------------------------------------------------------------------- T-HY

def test_hyphens_are_kept_and_never_swapped(tmp_path):
    soft = _parse(tmp_path, S.p(S.r("co"), S.r("<w:softHyphen/>"), S.r("operate")))
    nobreak = _parse(tmp_path, S.p(S.r("co"), S.r("<w:noBreakHyphen/>"), S.r("operate")))
    plain = _parse(tmp_path, S.p("co-operate"))
    assert soft.paragraphs[0].raw_text == "co­operate"
    assert nobreak.paragraphs[0].raw_text == "co‑operate"
    assert plain.paragraphs[0].raw_text == "co-operate"
    assert len({soft.document_fingerprint, nobreak.document_fingerprint, plain.document_fingerprint}) == 3
    assert {"code": "soft_hyphen", "severity": "warn", "paragraph_index": 0} in soft.findings
    assert {"code": "no_break_hyphen", "severity": "warn", "paragraph_index": 0} in nobreak.findings
    assert "soft_hyphen" in soft.paragraphs[0].flags and "no_break_hyphen" in nobreak.paragraphs[0].flags
    assert plain.findings == ()


def test_literal_hyphen_characters_in_text_are_unchanged(tmp_path):
    doc = _parse(tmp_path, S.p("a­b c‑d e-f"))
    assert doc.paragraphs[0].raw_text == "a­b c‑d e-f"


# ------------------------------------------------------------------------------------------------- T-IN

@pytest.mark.parametrize("ind, expect", [
    ('<w:ind w:firstLine="800"/>', 800), ('<w:ind w:firstLine="0"/>', 0), ('<w:ind w:left="400"/>', None),
    ('<w:ind w:firstLine="-5"/>', "invalid_indent"), ('<w:ind w:firstLine="1.5"/>', "invalid_indent"),
    ('<w:ind w:firstLine="abc"/>', "invalid_indent"), ('<w:ind w:firstLineChars="100"/>', "indent_variant"),
    ('<w:ind w:hanging="200"/>', "indent_variant"), ('<w:ind w:hangingChars="100"/>', "indent_variant"),
    ('<w:ind w:firstLine="200" w:hanging="0"/>', "indent_variant"),
])
def test_indent_rules(tmp_path, calls, ind, expect):
    body = S.p("Indented invented line.", ppr=ind)
    if isinstance(expect, str):
        assert _block(tmp_path, body).full_code == expect
        assert calls == []
    else:
        doc = _parse(tmp_path, body)
        p = doc.paragraphs[0]
        assert p.props["first_line_indent"] == expect
        assert doc.blocks[0]["first_line_indent"] == expect
        assert "ind" in p.props["ppr_keys"]


# ------------------------------------------------------------------------------------------------- T-SY

def test_symbol_placeholder_and_flag(tmp_path):
    doc = _parse(tmp_path, S.p(S.r("Mark "), S.r('<w:sym w:font="Symbol" w:char="F0B7"/>'), S.r(" here")))
    p = doc.paragraphs[0]
    assert p.raw_text == "Mark ⟦sym:Symbol:F0B7⟧ here"
    assert "sym" in p.flags
    assert {"code": "sym", "severity": "draft_flag", "paragraph_index": 0} in doc.findings


# ------------------------------------------------------------------------------------------- T-DNX / T-DNP

def _canary_para(text, indent=None):
    return {"kind": "paragraph", "runs": [{"text": text}], "first_line_indent": indent}


@pytest.mark.parametrize("blocks, code", [
    ([{"kind": "drawing"}], "docnorm_unresolved:U1"),
    ([_canary_para(f"\t{CANARY} line", indent=120)], "docnorm_unresolved:U2"),
    ([_canary_para(f"{CANARY}\tline")], "docnorm_unresolved:U3"),
    ([_canary_para(f" {CANARY} line")], "docnorm_unresolved:U4"),
])
def test_docnorm_unresolved_is_converted_to_a_block(blocks, code):
    with pytest.raises(DocxBlockError) as ei:
        parser_mod._docnorm_or_block(blocks)
    assert ei.value.full_code == code
    _assert_clean(ei.value)


@pytest.mark.parametrize("blocks", [[{"kind": "paragraph", "runs": "not-a-list"}], [{"kind": "invented"}],
                                    [_canary_para(CANARY, indent=-1)]])
def test_docnorm_error_is_an_internal_error(blocks):
    with pytest.raises(DocxParserInternalError) as ei:
        parser_mod._docnorm_or_block(blocks)
    assert ei.value.code == "docnorm_error"
    _assert_clean(ei.value)


def test_docnorm_message_without_u_code_is_an_internal_error(monkeypatch):
    def boom(_doc):
        raise docnorm_mod.DocnormUnresolved(f"no code here {CANARY}")
    monkeypatch.setattr(docnorm_mod, "normalize", boom)
    with pytest.raises(DocxParserInternalError) as ei:
        parser_mod._docnorm_or_block([_canary_para("x")])
    assert ei.value.code == "docnorm_unparsed"
    _assert_clean(ei.value)


@pytest.mark.parametrize("body, code", [
    (S.p(S.r("<w:tab/>", f"{CANARY} line"), ppr='<w:ind w:firstLine="120"/>'), "docnorm_unresolved:U2"),
    (S.p(S.r(f"{CANARY}", "<w:tab/>", "line")), "docnorm_unresolved:U3"),
    (S.p(f" {CANARY} line"), "docnorm_unresolved:U4"),
])
def test_docnorm_unresolved_through_the_parser(tmp_path, calls, body, code):
    e = _block(tmp_path, body)
    assert e.full_code == code
    assert len(calls) == 1


# -------------------------------------------------------------------------------------------- T-DN / T-DT

def test_parser_blocks_match_hand_built_blocks(tmp_path):
    doc = _parse(tmp_path, S.p("Alpha line.") + S.p() + S.tbl([[[S.p("Cell.")], [S.p("Cell.")]]]) +
                 S.p(S.r("<w:tab/>", "Lead tab line."), ppr='<w:ind w:firstLine="0"/>'))
    assert {b["kind"] for b in doc.blocks} <= {"paragraph", "table"}
    hand = [{"kind": "paragraph", "runs": [{"text": "Alpha line."}], "first_line_indent": None},
            {"kind": "paragraph", "runs": [], "first_line_indent": None},
            {"kind": "table", "rows": 1, "cols": 2},
            {"kind": "paragraph", "runs": [{"text": "\tLead tab line."}], "first_line_indent": 0}]
    assert doc.document_fingerprint == document_fingerprint({"blocks": hand})
    assert "lead_tab" in doc.paragraphs[4].flags      # paragraphs 2 and 3 are the two table cells


def test_metadata_only_difference(tmp_path):
    body = S.document(S.p("Same invented content."))
    a = parse_package(open_package(S.write(tmp_path, S.package(body, props=S.core_props("Writer A")), "a.docx")))
    b = parse_package(open_package(S.write(tmp_path, S.package(body, props=S.core_props("Writer B")), "b.docx")))
    assert a.document_fingerprint == b.document_fingerprint
    assert a.source_sha256 != b.source_sha256


def test_deterministic_and_independent_of_zip_order_and_compression(tmp_path):
    body = S.document(S.p("Line one.") + S.tbl([[[S.p("Cell.")]]]) + S.p(S.r("Two"), S.r("<w:br/>"), S.r("parts")))
    data = S.package(body)
    path = S.write(tmp_path, data, "det.docx")
    one = canonical_json(parse_package(open_package(path)).to_dict())
    two = canonical_json(parse_package(open_package(path)).to_dict())
    assert one == two
    ents = S.package_entries(body, level=1)
    stored = S.package_entries(body)
    for e in stored:
        e.method = 0
    variants = [S.zip_bytes(list(reversed(ents))), S.zip_bytes(stored),
                S.zip_bytes(S.package_entries(body, level=0))]
    ref = parse_package(open_package(path))
    for i, v in enumerate(variants):
        d = parse_package(open_package(S.write(tmp_path, v, f"v{i}.docx")))
        assert d.source_sha256 != ref.source_sha256
        assert [p.to_dict() for p in d.paragraphs] == [p.to_dict() for p in ref.paragraphs]
        assert d.document_fingerprint == ref.document_fingerprint
        assert d.blocks == ref.blocks


# ------------------------------------------------------------------------------------------------- T-LK

def test_no_writes_and_no_text_outside_the_result(tmp_path, capsys, caplog):
    bodies = [S.p(f"Visible {CANARY} line."), S.p(_X), S.p(f" {CANARY}"), S.p(S.r(CANARY, rpr="<w:vanish/>")),
              S.p(S.r('<w:br w:type="bogus"/>'), CANARY)]
    paths = [S.write(tmp_path, S.package(S.document(b)), f"lk{i}.docx") for i, b in enumerate(bodies)]
    before = _snapshot(tmp_path, REPO)
    results = []
    for path in paths:
        try:
            results.append(parse_package(open_package(path)))
        except (DocxBlockError, DocxParserInternalError) as e:
            _assert_clean(e, tmp_path)
    assert _snapshot(tmp_path, REPO) == before
    out = capsys.readouterr()
    assert CANARY not in out.out + out.err + caplog.text
    # the text itself is only in the parse result
    assert CANARY in results[0].paragraphs[0].raw_text
    assert all(CANARY not in canonical_json(f).decode() for f in results[0].findings)
