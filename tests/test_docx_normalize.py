"""S3 docx_normalize tests (DOCX_PARSER_SPEC_REV6_7_DRAFT_REV1 §14.7, §17). Synthetic data only."""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path

import pytest

from contracts.validate import validate
from pipeline import docx_normalize as N
from pipeline.docx_package import DocxBlockError, DocxParserInternalError
from pipeline.s4_staging import provenance_problems
from tests import docx_normalize_synth as Z
from tests import docx_structure_synth as T
from tests.s4_helpers import random_id

SRC = Path(N.__file__).read_text(encoding="utf-8")


def lab(i: int) -> str:
    """Option label "(a)"…"(d)" built at run time (like tests/docx_structure_synth.py), so this file holds no
    literal option-block text."""
    return "(" + T.LETTERS[i] + ")"


def labelled(lead: str, sentences, sep: str = " ") -> str:
    """`lead` followed by "(a) s1 (b) s2 …" assembled at run time."""
    return lead + sep.join(f"{lab(i)} {s}" for i, s in enumerate(sentences))


def reasons(ng):
    return [(r["code"], r["detail"]) for r in ng.draft_reasons]


def g1(nd):
    assert len(nd.groups) == 1
    return nd.groups[0]


# --------------------------------------------------------------------------------------------------- T-WS

def test_ws_constants_are_the_25_white_space_characters():
    sets = [N.WS_ASCII_R1, N.WS_LF, N.WS_CR, N.WS_XML_FORBIDDEN, N.WS_NON_ASCII]
    assert sum(len(s) for s in sets) == 25 == len(N.WS_ALL)
    assert len(N.WS_NON_ASCII) == 19 and "\r" not in N.WS_NON_ASCII
    for ch in ["\x1c", "\x1d", "\x1e", "\x1f", "\u180e", "\u200b", "\u2060", "\ufeff"]:
        assert ch not in N.WS_ALL


def test_source_does_not_use_isspace_or_backslash_s():
    assert "isspace(" not in SRC and "\\s" not in SRC
    assert not re.search(r"\.strip\(\)|\.split\(\)", SRC)


def test_only_public_method_a_is_imported():
    imports = re.findall(r"from pipeline\.docx_not_belong import (.+)", SRC)
    assert imports == ["reconstruct_method_a"]


# --------------------------------------------------------------------------------------------------- T-PF

def test_profile_loads_and_hash_is_byte_hash(tmp_path):
    import hashlib
    b = Z.profile_bytes()
    p = N.profile_from_bytes(b)
    assert p.profile_sha256 == hashlib.sha256(b).hexdigest()
    f = tmp_path / "prof.json"
    f.write_bytes(b)
    assert N.load_class_profile(f) == p


@pytest.mark.parametrize("mut,sub", [
    (lambda d: d.update(schema="teps-docx-class-profile/2"), "schema"),
    (lambda d: d.update(extra=1), "keys"),
    (lambda d: d["classes"].pop(), "classes"),
    (lambda d: d["classes"][0].update(blank="two"), "blank"),
    (lambda d: d["classes"][0].update(options="other"), "options"),
    (lambda d: d["classes"][0].update(directive_class="unknown"), "classes"),
    (lambda d: d["classes"][1].update(directive_class=d["classes"][0]["directive_class"]), "classes"),
])
def test_profile_errors(mut, sub):
    d = Z.profile_dict()
    mut(d)
    with pytest.raises(N.DocxProfileError) as e:
        N.profile_from_bytes(json.dumps(d).encode())
    assert e.value.code == f"profile_invalid:{sub}"


@pytest.mark.parametrize("data,sub", [(b"\xef\xbb\xbf{}", "encoding"), (b"\xff", "encoding"), (b"[1]", "json"),
                                      (b'{"a": NaN}', "json"), (b'{"schema": 1, "schema": 2}', "duplicate_key"),
                                      (b" " * (64 * 1024 + 1), "too_large")])
def test_profile_byte_errors(data, sub):
    with pytest.raises(N.DocxProfileError) as e:
        N.profile_from_bytes(data)
    assert e.value.code == f"profile_invalid:{sub}"


def test_profile_rejects_link(tmp_path):
    f = tmp_path / "prof.json"
    f.write_bytes(Z.profile_bytes())
    link = tmp_path / "link.json"
    try:
        link.symlink_to(f)
    except OSError:
        pytest.skip("symlink not available")
    with pytest.raises(N.DocxProfileError) as e:
        N.load_class_profile(link)
    assert e.value.code.startswith("profile_invalid:input")


# ------------------------------------------------------------------------------------- normal own groups

def test_own_group_with_stem_records_and_provenance(tmp_path):
    body = T.directive(0) + Z.para("  Alpha beta.  ") + Z.para("Q: What is it?") + Z.opts()
    pd, sd, nd = Z.run(tmp_path, body)
    g = g1(nd)
    assert g.draft is None and g.draft_reasons == ()
    assert g.passage["item"] == {"kind": "reading_passage", "format": "other", "text": "Alpha beta."}
    assert g.passage["provenance"]["fields"]["text"] == [{"span": [0, 11], "src": "para", "para": 1, "chars": [2, 13]}]
    q = g.questions[0]
    assert q["item"]["stem"] == "What is it?" and q["item"]["question_type"] == "other"
    assert [o["text"] for o in q["item"]["options"]] == ["alpha one", "bravo two", "cobble three", "dorrin four"]
    assert q["answer_slot"] == 2 and q["answer_source"]["marker"] == "tab"
    assert q["answer_source"]["first_line_twips"] is None
    assert q["item_key"] == f"k2|rq|{Z.SOURCE_ID}|g001|q01"
    assert g.passage["item_key"] == f"k2|rp|{Z.SOURCE_ID}|g001"
    assert {"check_id": "DX10", "category": "answer_mapping", "result": "pass"} in q["checks"]
    assert q["requires_human_review"] is False
    assert {"para": 2, "chars": [0, 3], "reason": "question_label"} in q["provenance"]["excluded"]
    assert "verified" not in json.dumps(nd.to_dict())


def test_option_head_tokens_case_3_and_4(tmp_path):
    body = (T.directive(0) + Z.para("Text.") + Z.para("Q: What?") +
            Z.opt(0, raw=" \t" + lab(0) + " Gamma ") + Z.opt(1, raw=lab(1) + "   Delta") + Z.opt(2, "x") + Z.opt(3, "y"))
    pd, sd, nd = Z.run(tmp_path, body)
    q = g1(nd).questions[0]
    f = q["provenance"]["fields"]
    assert f["options[slot=1].text"][0]["chars"] == [6, 11] and q["item"]["options"][0]["text"] == "Gamma"
    assert f["options[slot=1].label"][0]["chars"] == [3, 4]
    assert f["options[slot=2].text"][0]["chars"] == [6, 11] and q["item"]["options"][1]["text"] == "Delta"
    ex = q["provenance"]["excluded"]
    assert {"para": 3, "chars": [0, 3], "reason": "label_token"} in ex
    assert {"para": 4, "chars": [2, 4], "reason": "label_token"} in ex
    assert q["answer_slot"] == 1


def test_record_validates_with_ids_filled(tmp_path):
    body = T.directive(0) + Z.para("Alpha beta.") + Z.para("Q: What is it?") + Z.opts()
    pd, sd, nd = Z.run(tmp_path, body)
    g = g1(nd)
    paras = {p.index: p.raw_text for p in pd.paragraphs}
    pid = random_id("rdp")
    pitem = dict(g.passage["item"], schema_version="2.1", synthetic=True, passage_id=pid,
                 review={"status": "needs_review"})
    q = g.questions[0]
    opts = [dict(o, option_id=random_id("opt")) for o in q["item"]["options"]]
    for o in opts:
        o.pop("slot")
    qitem = dict(q["item"], schema_version="2.1", synthetic=True, question_id=random_id("rdq"), passage_id=pid,
                 options=opts, review={"status": "needs_review"},
                 answer={"option_id": opts[q["answer_slot"] - 1]["option_id"], "status": "review_required",
                         "origin": "answer_key"})

    def ing(r, **extra):
        d = {"source_kind": "docx", "source_sha256": pd.source_sha256, "source_ref": r["source_ref"],
             "pipeline_version": "docx-ingest/test", "checks": r["checks"],
             "requires_human_review": r["requires_human_review"], "item_key": r["item_key"], "approvals": {},
             "provenance": r["provenance"]}
        d.update(extra)
        return d
    prec = {"schema_version": "2.3", "synthetic": True, "record_type": "reading_passage", "item": pitem,
            "ingest": ing(g.passage)}
    qrec = {"schema_version": "2.3", "synthetic": True, "record_type": "reading_question", "item": qitem,
            "ingest": ing(q, answer_state="present", answer_source=q["answer_source"])}
    assert validate(prec) == [] and validate(qrec, passages={pid: pitem}) == []
    assert provenance_problems(prec, paragraphs=paras) == [] and provenance_problems(qrec, paragraphs=paras) == []


def test_double_q_label_and_mid_passage_q_label_warn(tmp_path):
    body = (T.directive(0) + Z.para("Lead text.") + Z.para("Q: inline words") + Z.para("Q. Q: What?") + Z.opts())
    pd, sd, nd = Z.run(tmp_path, body)
    g = g1(nd)
    assert g.passage["item"]["text"] == "Lead text.\nQ: inline words"
    assert any(c["check_id"] == "DX01" for c in g.passage["checks"]) and g.passage["requires_human_review"]
    q = g.questions[0]
    assert q["item"]["stem"] == "What?" and any(c["check_id"] == "DX01" for c in q["checks"])


def test_stemless_passage_start_q_label_removed(tmp_path):
    body = T.directive(1) + Z.para("Q:Alpha ____ beta.") + Z.opts()
    pd, sd, nd = Z.run(tmp_path, body)
    g = g1(nd)
    assert g.passage["item"]["text"] == "Alpha [[BLANK]] beta."
    ex = g.passage["provenance"]["excluded"]
    assert {"para": 1, "chars": [0, 2], "reason": "question_label"} in ex
    assert {"para": 1, "chars": [8, 12], "reason": "underscore_token"} in ex
    assert g.questions[0]["item"]["stem"] == "" and g.questions[0]["provenance"]["fields"]["stem"] == []


def test_number_remnant_paragraph_two_questions(tmp_path):
    body = (T.directive(0) + Z.para("Shared text.") + Z.para("Q: One?") + Z.opts() + T.number(2) +
            Z.para("Q: Two?") + Z.opts(answer=3))
    pd, sd, nd = Z.run(tmp_path, body)
    g = g1(nd)
    assert len(g.questions) == 2 and g.draft is None
    q2 = g.questions[1]
    assert q2["item_key"].endswith("|q02")
    num = [x for x in q2["provenance"]["excluded"] if x["reason"] == "number_remnant"]
    assert len(num) == 1


# -------------------------------------------------------------------------------------------- T-BL blanks

@pytest.mark.parametrize("text,detail", [("No blank here.", "count:0"), ("A ____ and ____.", "count:2"),
                                         ("Short __ run ____.", "short_run")])
def test_blank_count_cases(tmp_path, text, detail):
    pd, sd, nd = Z.run(tmp_path, T.directive(1) + Z.para(text) + Z.opts())
    assert ("blank_count", detail) in reasons(g1(nd))


def test_blank_in_option_and_wrong_class(tmp_path):
    body = T.directive(1) + Z.para("A ____ b.") + Z.opts(("x ____ y", "b", "c", "d"))
    assert ("blank_count", "in_option") in reasons(g1(Z.run(tmp_path, body)[2]))
    body = T.directive(0) + Z.para("A ____ b.") + Z.para("Q: x?") + Z.opts()
    assert ("blank_count", "wrong_class") in reasons(g1(Z.run(tmp_path, body)[2]))


# -------------------------------------------------------------------------- T-EW / T-CR / T-LB / T-CC / D-7

def test_tab_in_option_text(tmp_path):
    body = T.directive(0) + Z.para("P.") + Z.para("Q: x?") + Z.opts(("A\tB", "b", "c", "d"))
    pd, sd, nd = Z.run(tmp_path, body)
    assert reasons(g1(nd)) == [("unsupported_structure", "tab_in_text")]


@pytest.mark.parametrize("stem", ["Q:\u00a0What?", "1.\u00a0Q: What?"])
def test_edge_whitespace_stem(tmp_path, stem):
    pd, sd, nd = Z.run(tmp_path, T.directive(0) + Z.para("P.") + Z.para(stem) + Z.opts())
    g = g1(nd)
    assert g.draft is not None
    if stem.startswith("Q"):
        assert reasons(g) == [("unsupported_structure", "edge_whitespace")]


def test_edge_whitespace_option_and_inner_nbsp_kept(tmp_path):
    body = T.directive(0) + Z.para("Alpha\u00a0beta.") + Z.para("Q: x?") + Z.opts(("\u00a0Text", "b", "c", "d"))
    assert reasons(g1(Z.run(tmp_path, body)[2])) == [("unsupported_structure", "edge_whitespace")]
    body = T.directive(0) + Z.para("Alpha\u00a0beta.") + Z.para("Q: x?") + Z.opts()
    g = g1(Z.run(tmp_path, body)[2])
    assert g.draft is None and g.passage["item"]["text"] == "Alpha\u00a0beta."


def test_inner_cr_is_control_character_and_edge_cr_is_edge(tmp_path):
    body = T.directive(0) + Z.para(Z.xml_t("Alpha&#13;beta.")) + Z.para("Q: x?") + Z.opts()
    assert reasons(g1(Z.run(tmp_path, body)[2])) == [("unsupported_structure", "control_character")]
    body = T.directive(0) + Z.para("P.") + Z.para(Z.xml_t("Q:&#13;What?")) + Z.opts()
    assert reasons(g1(Z.run(tmp_path, body)[2])) == [("unsupported_structure", "edge_whitespace")]


def test_lf_in_text_is_text_line_break(tmp_path):
    body = T.directive(0) + Z.para("P.") + Z.para(Z.xml_t("Q: What&#10;now?")) + Z.opts()
    assert reasons(g1(Z.run(tmp_path, body)[2])) == [("unsupported_structure", "text_line_break")]


# ----------------------------------------------------------------------------------------------- D-05

D05_PASSAGE = labelled("Lead words. ", ("Sentence one here.", "Sentence two here.", "Sentence three here.",
                                        "Last one."))


def d05_body(passage=D05_PASSAGE, option_texts=("", "", "", ""), answer=2):
    return T.directive(2) + Z.para(passage) + "".join(
        Z.opt(i, t, mark=(i == answer)) for i, t in enumerate(option_texts))


def test_d05_success(tmp_path):
    pd, sd, nd = Z.run(tmp_path, d05_body())
    g = g1(nd)
    assert g.draft is None
    q = g.questions[0]
    assert [o["text"] for o in q["item"]["options"]] == ["Sentence one here.", "Sentence two here.",
                                                         "Sentence three here.", "Last one."]
    assert q["item"]["question_type"] == "irrelevant_sentence" and q["requires_human_review"] is True
    sp = q["provenance"]["fields"]["options[slot=1].text"][0]
    assert sp["derived"] == "passage_sentence" and sp["para"] == 1
    assert g.passage["item"]["text"] == "Lead words. [[a]] Sentence one here. [[b]] Sentence two here. " \
                                        "[[c]] Sentence three here. [[d]] Last one."
    assert q["answer_slot"] == 3


@pytest.mark.parametrize("opt_texts", [("", "", "", ""), ])
@pytest.mark.parametrize("raw_a", ["(a)", "(a) ", "(a) \t", "(a)\t"])
def test_tnb7_label_only_boundary(tmp_path, raw_a, opt_texts):
    body = T.directive(2) + Z.para(D05_PASSAGE) + Z.opt(0, raw=raw_a) + Z.opt(1, "") + \
        Z.opt(2, "", mark=True) + Z.opt(3, "")
    g = g1(Z.run(tmp_path, body)[2])
    assert g.draft is None


@pytest.mark.parametrize("raw_a", ["(a) \u00a0"])
def test_tnb7_nbsp_end_blocks_in_s1(tmp_path, raw_a):
    body = T.directive(2) + Z.para(D05_PASSAGE) + Z.opt(0, raw=raw_a) + Z.opt(1, "") + \
        Z.opt(2, "", mark=True) + Z.opt(3, "")
    with pytest.raises(DocxBlockError) as e:
        Z.run(tmp_path, body)
    assert e.value.full_code == "docnorm_unresolved:U4"


def test_tnb7_cr_end_blocks_in_s1(tmp_path):
    body = T.directive(2) + Z.para(D05_PASSAGE) + S_opt_xml("(a)&#13;") + Z.opt(1, "") + \
        Z.opt(2, "", mark=True) + Z.opt(3, "")
    with pytest.raises(DocxBlockError) as e:
        Z.run(tmp_path, body)
    assert e.value.full_code == "docnorm_unresolved:U4"


def S_opt_xml(xml):
    return Z.para(Z.xml_t(xml))


def test_tnb7_unit_nbsp_option_reason():
    p = N._analyse_option("(a) \u00a0", 0, 1)
    N._fragment_checks(p, option=True)
    assert p.fragment == "\u00a0" and ("unsupported_structure", "edge_whitespace") in p.reasons


def test_d05_texted_and_multiple(tmp_path):
    g = g1(Z.run(tmp_path, d05_body(option_texts=("", "Sentence two here.", "", "")))[2])
    assert reasons(g) == [("label_unresolved", "d05_texted_options")]
    body = d05_body() + T.number(2) + Z.opt(0, "") + Z.opt(1, "", mark=True) + Z.opt(2, "") + Z.opt(3, "")
    g = g1(Z.run(tmp_path, body)[2])
    assert ("label_unresolved", "d05_multiple_questions") in reasons(g)


def test_d05_precondition_failure_has_no_number(tmp_path):
    g = g1(Z.run(tmp_path, d05_body(passage="No tokens at all in this passage."))[2])
    assert reasons(g) == [("label_unresolved", "d05_precondition")]


def test_d05_line_break_blocks_the_call(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(N, "reconstruct_method_a", lambda *a: calls.append(a))
    body = T.directive(2) + Z.para(Z.xml_t(labelled("Lead. ", ("One.", "Two.&#10;", "Three.", "Four."), sep=" ").replace("&#10; ", "&#10;"))) + \
        "".join(Z.opt(i, "", mark=(i == 0)) for i in range(4))
    g = g1(Z.run(tmp_path, body)[2])
    assert reasons(g) == [("unsupported_structure", "text_line_break")] and calls == []


@pytest.mark.parametrize("bad,code", [
    (lambda r: r.pop("ok"), "method_a_result"),
    (lambda r: r["options"].pop(), "method_a_result"),
    (lambda r: r.update(token_paragraph=True), "method_a_result"),
    (lambda r: r["options"][0].update(chars=tuple(r["options"][0]["chars"])), "method_a_result"),
    (lambda r: r.update(passage_text=r["passage_text"] + "x"), "method_a_result"),
    (lambda r: r.update(answer_slot=1), "method_a_result"),
])
def test_method_a_result_contract(tmp_path, monkeypatch, bad, code):
    real = N.reconstruct_method_a

    def fake(*a):
        r = copy.deepcopy(real(*a))
        bad(r)
        return r
    monkeypatch.setattr(N, "reconstruct_method_a", fake)
    with pytest.raises(DocxParserInternalError) as e:
        Z.run(tmp_path, d05_body())
    assert e.value.code == code


def test_method_a_call_error(tmp_path, monkeypatch):
    def boom(*a):
        raise RuntimeError("synthetic canary text")
    monkeypatch.setattr(N, "reconstruct_method_a", boom)
    with pytest.raises(DocxParserInternalError) as e:
        Z.run(tmp_path, d05_body())
    assert e.value.code == "method_a_call" and "canary" not in str(e.value)


def test_method_a_input_marker_check(tmp_path, monkeypatch):
    real = N._group

    def tamper(parsed, g, *rest):
        q = g.questions[0]
        q2 = type(q)(q.question_ordinal, q.stem_index, q.remnant_indices, q.option_indices, None)
        g2 = type(g)(**{**g.__dict__, "questions": (q2,)})
        return real(parsed, g2, *rest)
    monkeypatch.setattr(N, "_group", tamper)
    with pytest.raises(DocxParserInternalError) as e:
        Z.run(tmp_path, d05_body())
    assert e.value.code == "method_a_input"


def test_c9_detects_derived_outside_passage(tmp_path, monkeypatch):
    real = N._label_positions

    def shift(raw, opts, pt):
        out = real(raw, opts, pt)
        for o in opts:
            o["para"] = 0
        return out
    monkeypatch.setattr(N, "_label_positions", shift)
    with pytest.raises(DocxParserInternalError) as e:
        Z.run(tmp_path, d05_body())
    assert e.value.code in ("self_check_c1", "self_check_c9")


# ----------------------------------------------------------------------------------------------- D-06

D06_PASSAGE = labelled("Lead. ", ("First line here.", "Second line here.", "Third line here.", "Fourth line here."))


def test_d06_success_and_mismatch(tmp_path):
    texts = ("First line here.", "Second line here.", "Third line here.", "Fourth line here.")
    body = T.directive(5) + Z.para(D06_PASSAGE) + Z.opts(texts)
    g = g1(Z.run(tmp_path, body)[2])
    assert g.draft is None and g.passage["item"]["text"].startswith("Lead. [[a]] First line here.")
    q = g.questions[0]
    assert not any("derived" in sp for v in q["provenance"]["fields"].values() for sp in v)
    body = T.directive(5) + Z.para(D06_PASSAGE) + Z.opts(("First line here.", "Other words.", "Third line here.",
                                                         "Fourth line here."))
    assert reasons(g1(Z.run(tmp_path, body)[2])) == [("label_unresolved", "d06_sentence_mismatch:b")]


def test_d06_multiple_questions(tmp_path):
    texts = ("First line here.", "Second line here.", "Third line here.", "Fourth line here.")
    body = T.directive(5) + Z.para(D06_PASSAGE) + Z.opts(texts) + T.number(2) + Z.opts(texts, answer=0)
    assert ("label_unresolved", "d06_multiple_questions") in reasons(g1(Z.run(tmp_path, body)[2]))


# ------------------------------------------------------------------------------------- T-RS / T-DR / misc

def test_reason_collection_dedup_and_order():
    codes = frozenset({"label_unresolved", "unsupported_structure", "blank_count", "numbering_gap"})
    got = N._collect([("unsupported_structure", "edge_whitespace")] * 3 +
                     [("unsupported_structure", "control_character"), ("label_unresolved", "d06_precondition"),
                      ("label_unresolved", "d05_multiple_questions")], codes)
    assert [r["detail"] for r in got] == ["d05_multiple_questions", "d06_precondition", "edge_whitespace",
                                          "control_character"]
    with pytest.raises(DocxParserInternalError):
        N._collect([("label_unresolved", "unknown_thing")], codes)


def test_s2_draft_group_passes_through(tmp_path):
    body = T.directive(0) + Z.para("P.") + Z.para("no label stem") + Z.opts()
    g = g1(Z.run(tmp_path, body)[2])
    assert reasons(g) == [("parse_failure", "missing_stem_label")] and g.passage is None and g.group_fingerprint


def test_determinism(tmp_path):
    body = T.directive(0) + Z.para("Alpha.") + Z.para("Q: x?") + Z.opts() + d05_body()
    a = Z.run(tmp_path, body)[2].to_dict()
    b = Z.run(tmp_path, body)[2].to_dict()
    assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)
