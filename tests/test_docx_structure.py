"""DOCX parser S2: directive configuration and document structure (parser specification rev. 5, §5, §6, §14.5).

Synthetic packages and invented configurations only (tests/docx_structure_synth.py). No real directive wording,
no real document, no real configuration file.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import traceback

import pytest

import contracts.docnorm as docnorm_mod
from contracts.hashes import canonical_json
from pipeline import docx_structure as ST
from pipeline.docx_package import DocxBlockError, DocxParserInternalError
from pipeline.docx_structure import (CONFIG_SCHEMA, DRAFT_PRIORITY, ROLES, DirectiveConfig, DocxConfigError,
                                     build_structure, config_from_bytes, load_directive_config)
from tests import docx_structure_synth as Y
from tests import docx_synth as S

CANARY = "CanaryStructQv"
STEM_CLS = Y.STEM.index(True)            # a class index whose test configuration says stem: true
PLAIN_CLS = Y.STEM.index(False)          # a class index whose test configuration says stem: false


@pytest.fixture
def cfg(tmp_path):
    return load_directive_config(Y.write_config(tmp_path))


def _build(tmp_path, body, config=None, **kw):
    parsed = Y.parsed(tmp_path, body, **kw)
    return build_structure(parsed, config or load_directive_config(Y.write_config(tmp_path, name="c.json")))


def _reasons(g):
    return [f"{r['code']}:{r['detail']}" for r in g.draft_reasons]


def _cfg_error(data: bytes) -> str:
    with pytest.raises(DocxConfigError) as ei:
        config_from_bytes(data)
    return ei.value.code


# =========================================================================================== T-CF configuration

def test_constants_and_schema_version():
    assert CONFIG_SCHEMA == "teps-docx-directive-config/2"
    assert ST.CONFIG_MAX_BYTES == 64 * 1024 and ST.MAX_PATTERN_CHARS == 512
    assert ROLES == ("directive", "passage", "stem", "number_only", "option", "empty", "table")
    assert len(Y.CLASSES) == 6


def test_valid_config_loads(tmp_path):
    path = Y.write_config(tmp_path)
    c = load_directive_config(path)
    assert isinstance(c, DirectiveConfig) and c.schema == CONFIG_SCHEMA
    assert c.config_sha256 == hashlib.sha256(path.read_bytes()).hexdigest()
    assert [x[0] for x in c.classes] == sorted(Y.CLASSES)
    assert {x[0]: x[1] for x in c.classes} == dict(zip(Y.CLASSES, Y.STEM))


def test_version_1_and_other_schemas_refused():
    for s in ("teps-docx-directive-config/1", "teps-docx-directive-config/3", "", None, 2):
        assert _cfg_error(Y.config_bytes(Y.config_dict(schema=s))) == "config_invalid:schema"


@pytest.mark.parametrize("bad", [0, 1, "true", "false", None, [], {}, 0.0])
def test_stem_must_be_a_json_boolean(bad):
    d = Y.config_dict()
    d["classes"][2]["stem"] = bad
    assert _cfg_error(Y.config_bytes(d)) == "config_invalid:stem"


def test_stem_missing_is_refused():
    d = Y.config_dict()
    del d["classes"][3]["stem"]
    assert _cfg_error(Y.config_bytes(d)) == "config_invalid:classes"


def test_every_class_needs_an_explicit_stem_value():
    for i in range(6):
        d = Y.config_dict()
        del d["classes"][i]["stem"]
        assert _cfg_error(Y.config_bytes(d)) == "config_invalid:classes"


@pytest.mark.parametrize("mutate", [
    lambda d: d["classes"].pop(),                                        # a class missing
    lambda d: d["classes"].append(dict(d["classes"][0])),                # 7 entries
    lambda d: d["classes"].__setitem__(5, dict(d["classes"][0])),        # duplicate class name
    lambda d: d["classes"][1].__setitem__("directive_class", "not_a_class"),
    lambda d: d["classes"][1].__setitem__("directive_class", 7),
    lambda d: d["classes"][1].__setitem__("extra", 1),
    lambda d: d["classes"][1].pop("match"),
    lambda d: d.__setitem__("classes", {}),
    lambda d: d.__setitem__("classes", "x"),
    lambda d: d["classes"].__setitem__(0, "not an object"),
])
def test_class_list_errors(mutate):
    d = Y.config_dict()
    mutate(d)
    assert _cfg_error(Y.config_bytes(d)) == "config_invalid:classes"


@pytest.mark.parametrize("match", [
    {"all_of": []}, {"all_of": [""]}, {"all_of": ["   "]}, {"all_of": ["a", "a"]}, {"all_of": "word"},
    {"all_of": [1]}, {"any_of": ["word"]}, {"all_of": ["word"], "x": 1}, [], "word", None,
])
def test_match_errors(match):
    d = Y.config_dict()
    d["classes"][4]["match"] = match
    assert _cfg_error(Y.config_bytes(d)) == "config_invalid:match"


def test_two_classes_with_the_same_fragment_set_are_refused():
    d = Y.config_dict()
    d["classes"][1]["match"] = {"all_of": list(reversed(d["classes"][0]["match"]["all_of"]))}
    assert _cfg_error(Y.config_bytes(d)) == "config_invalid:match"


@pytest.mark.parametrize("gs", [
    {"pattern": ""}, {"pattern": "x" * 513}, {"pattern": "(unclosed"}, {"pattern": "[z-a]"},
    {"pattern": "a*"}, {"pattern": "(?:)"}, {"pattern": "^"}, {"pattern": "x|"}, {"pattern": 5},
    {"pattern": None}, {}, {"pattern": "x", "flags": "i"}, "^x", None,
])
def test_group_start_pattern_errors(gs):
    assert _cfg_error(Y.config_bytes(Y.config_dict(group_start=gs))) == "config_invalid:pattern"


def test_pattern_length_limit_boundary():
    ok = "Z" * 512
    c = config_from_bytes(Y.config_bytes(Y.config_dict(group_start={"pattern": ok})))
    assert c.group_start.pattern == ok


@pytest.mark.parametrize("raw,code", [
    (b"\xef\xbb\xbf" + Y.config_bytes(), "config_invalid:encoding"),
    (b'{"schema": "\xff"}', "config_invalid:encoding"),
    (b"{not json", "config_invalid:json"),
    (b"[]", "config_invalid:json"),
    (b'"text"', "config_invalid:json"),
    (b'{"schema": NaN}', "config_invalid:json"),
    (b'{"schema": Infinity}', "config_invalid:json"),
    (b"[" * 30000 + b"]" * 30000, "config_invalid:json"),       # deep nesting under the size limit
    (b'{"schema": "a", "schema": "b"}', "config_invalid:duplicate_key"),
])
def test_bytes_level_errors(raw, code):
    assert _cfg_error(raw) == code


def test_nested_duplicate_key_is_refused():
    raw = Y.config_bytes().replace(b'"pattern":', b'"pattern": "x", "pattern":', 1)
    assert _cfg_error(raw) == "config_invalid:duplicate_key"


@pytest.mark.parametrize("over", [{"extra": 1}, {"header_lines": {"patterns": ["x"]}}])
def test_unknown_top_level_keys_are_refused(over):
    assert _cfg_error(Y.config_bytes(Y.config_dict(**over))) == "config_invalid:keys"


@pytest.mark.parametrize("missing", ["schema", "group_start", "classes"])
def test_missing_top_level_keys_are_refused(missing):
    d = Y.config_dict()
    del d[missing]
    assert _cfg_error(Y.config_bytes(d)) == "config_invalid:keys"


def test_size_limit(tmp_path):
    base = Y.config_bytes()
    exact = base + b" " * (ST.CONFIG_MAX_BYTES - len(base))
    assert config_from_bytes(exact).config_sha256 == hashlib.sha256(exact).hexdigest()
    assert load_directive_config(Y.write_config(tmp_path, raw=exact)).config_sha256 == hashlib.sha256(exact).hexdigest()
    over = exact + b" "
    assert _cfg_error(over) == "config_invalid:too_large"
    with pytest.raises(DocxConfigError) as ei:
        load_directive_config(Y.write_config(tmp_path, raw=over, name="big.json"))
    assert ei.value.code == "config_invalid:too_large"


def test_missing_file_and_directory(tmp_path):
    with pytest.raises(DocxConfigError) as ei:
        load_directive_config(tmp_path / "absent.json")
    assert ei.value.code == "config_invalid:input:not_regular_file"
    with pytest.raises(DocxConfigError) as ei:
        load_directive_config(tmp_path)
    assert ei.value.code == "config_invalid:input:not_regular_file"


def _symlink_or_skip(target, link):
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError) as e:
        pytest.skip(f"creating symlinks is not permitted here ({type(e).__name__}); on Windows this needs "
                    "Developer Mode or administrator rights")


def test_symlinked_config_is_refused(tmp_path):
    real = Y.write_config(tmp_path)
    link = tmp_path / "link.json"
    _symlink_or_skip(real, link)
    with pytest.raises(DocxConfigError) as ei:
        load_directive_config(link)
    assert ei.value.code == "config_invalid:input:symlink"


def test_reparse_point_config_is_refused(tmp_path, monkeypatch):
    path = Y.write_config(tmp_path)
    real_lstat = os.lstat

    class _St:
        def __init__(self, st):
            self._st = st
            self.st_file_attributes = 0x400

        def __getattr__(self, n):
            return getattr(self._st, n)

    monkeypatch.setattr(os, "lstat", lambda p, *a, **k: _St(real_lstat(p, *a, **k)))
    with pytest.raises(DocxConfigError) as ei:
        load_directive_config(path)
    assert ei.value.code == "config_invalid:input:reparse_point"


def test_config_hash_is_deterministic_and_byte_based(tmp_path):
    a = load_directive_config(Y.write_config(tmp_path, name="a.json"))
    b = load_directive_config(Y.write_config(tmp_path, name="b.json"))
    c = load_directive_config(Y.write_config(tmp_path, name="c.json", indent=2))   # whitespace only differs
    assert a.config_sha256 == b.config_sha256 != c.config_sha256
    assert a.config_sha256 == hashlib.sha256(Y.config_bytes()).hexdigest()
    body = Y.group(STEM_CLS) + Y.group(PLAIN_CLS, number_=2)
    parsed = Y.parsed(tmp_path, body)
    da, dc = build_structure(parsed, a).to_dict(), build_structure(parsed, c).to_dict()
    assert da.pop("config_sha256") != dc.pop("config_sha256")
    assert da == dc


def test_config_errors_and_repr_hold_no_fragment_pattern_or_path(tmp_path):
    secret = CANARY + "Frag"
    d = Y.config_dict()
    d["classes"][0]["match"] = {"all_of": [secret, secret]}
    path = Y.write_config(tmp_path, d, name=CANARY + ".json")
    with pytest.raises(DocxConfigError) as ei:
        load_directive_config(path)
    text = str(ei.value) + "".join(traceback.format_exception(ei.value))
    assert CANARY not in text and str(tmp_path) not in text
    d = Y.config_dict(group_start={"pattern": "(" + CANARY})
    with pytest.raises(DocxConfigError) as ei:
        config_from_bytes(Y.config_bytes(d))
    assert CANARY not in str(ei.value) + "".join(traceback.format_exception(ei.value))
    good = Y.config_dict()
    good["classes"][0]["match"] = {"all_of": [CANARY + "Ok"]}
    good["group_start"] = {"pattern": r"^[0-9]+\. " + CANARY}
    c = config_from_bytes(Y.config_bytes(good))
    assert CANARY not in repr(c)
    assert Y.LEAD[1] not in repr(c) and Y.KEY[1] not in repr(c)


# ============================================================================================ T-ST structure

def test_groups_ranges_and_roles(tmp_path):
    body = (Y.group(STEM_CLS, passages=2) + Y.empty() +
            Y.group(PLAIN_CLS, number_=2) +
            Y.group(STEM_CLS, number_=3) + Y.empty())
    s = _build(tmp_path, body)
    assert [g.group_ordinal for g in s.groups] == [1, 2, 3]
    r = [g.paragraph_index_range for g in s.groups]
    assert r[0][0] == 0 and r[-1][1] == s.paragraph_count
    assert all(a[1] == b[0] for a, b in zip(r, r[1:]))
    assert [g.directive_index for g in s.groups] == [x[0] for x in r]
    assert len(s.roles) == s.paragraph_count and set(s.roles) <= set(ROLES)
    g1 = s.groups[0]
    assert s.roles[g1.directive_index] == "directive"
    assert [s.roles[i] for i in g1.passage_indices] == ["passage", "passage"]
    q = g1.questions[0]
    assert s.roles[q.stem_index] == "stem" and [s.roles[i] for i in q.option_indices] == ["option"] * 4
    assert all(g.draft is None and g.draft_reasons == () for g in s.groups)
    assert s.structure_violations == ()
    assert s.roles.count("empty") == 2


def test_directive_class_from_configuration(tmp_path):
    body = "".join(Y.group(i, number_=i + 1) for i in range(6))
    s = _build(tmp_path, body)
    assert [g.directive_class for g in s.groups] == list(Y.CLASSES)
    for i, g in enumerate(s.groups):
        assert (g.questions[0].stem_index is not None) == Y.STEM[i]


def test_stem_follows_the_configuration_not_the_class_name(tmp_path):
    """The same document gives a stem or not depending only on the configured value."""
    body = Y.directive(PLAIN_CLS) + Y.passage() + Y.stem() + Y.options()
    d = Y.config_dict()
    s_off = build_structure(Y.parsed(tmp_path, body), config_from_bytes(Y.config_bytes(d)))
    d["classes"][PLAIN_CLS]["stem"] = True
    s_on = build_structure(Y.parsed(tmp_path, body), config_from_bytes(Y.config_bytes(d)))
    assert s_off.groups[0].questions[0].stem_index is None
    assert s_off.roles[2] == "passage" and s_off.groups[0].passage_indices == (1, 2)
    assert s_on.groups[0].questions[0].stem_index == 2 and s_on.roles[2] == "stem"
    assert s_on.groups[0].passage_indices == (1,)
    assert s_on.groups[0].draft is None and s_off.groups[0].draft is None


def test_roles_cover_all_seven_values(tmp_path):
    body = (Y.directive(STEM_CLS) + Y.passage() + Y.empty() + S.tbl([[[S.p("Cell text.")]]]) + Y.stem() +
            Y.options() + Y.number(2) + Y.stem() + Y.options())
    s = _build(tmp_path, body)
    assert set(s.roles) == set(ROLES)
    assert len(s.roles) == s.paragraph_count


def test_two_question_group_shares_one_passage(tmp_path):
    body = (Y.directive(STEM_CLS) + Y.passage("First.") + Y.passage("Second.") + Y.number(1) + Y.stem() +
            Y.options(0) + Y.number(2) + Y.stem() + Y.options(3, "indent"))
    s = _build(tmp_path, body)
    g = s.groups[0]
    assert g.draft is None, _reasons(g)
    assert g.passage_indices == (1, 2)
    q1, q2 = g.questions
    assert (q1.question_ordinal, q2.question_ordinal) == (1, 2)
    assert q1.remnant_indices == (3,) and q2.remnant_indices == (9,)
    assert s.roles[3] == s.roles[9] == "number_only"
    assert q1.marker == {"kind": "tab", "paragraph_index": q1.option_indices[0], "first_line_twips": None}
    assert q2.marker == {"kind": "first_line_indent", "paragraph_index": q2.option_indices[3],
                         "first_line_twips": Y.MARK_INDENT}


def test_number_remnant_mismatch(tmp_path):
    body = (Y.directive(STEM_CLS) + Y.passage() + Y.number(1) + Y.stem() + Y.options() +
            Y.number(3) + Y.stem() + Y.options())
    g = _build(tmp_path, body).groups[0]
    assert _reasons(g) == ["numbering_gap:remnant:3"]
    assert g.draft == {"code": "numbering_gap", "detail": "remnant:3"}


def test_empty_paragraphs_between_options_are_allowed(tmp_path):
    opts = "".join(Y.option(i, mark="tab" if i == 2 else None) + Y.empty() for i in range(4))
    s = _build(tmp_path, Y.directive(PLAIN_CLS) + Y.passage() + opts)
    g = s.groups[0]
    assert g.draft is None and len(g.questions) == 1
    assert len(g.questions[0].option_indices) == 4
    assert g.questions[0].marker["paragraph_index"] == g.questions[0].option_indices[2]


@pytest.mark.parametrize("count", [3, 5])
def test_option_count(tmp_path, count):
    body = Y.directive(PLAIN_CLS) + Y.passage() + Y.options(0, count=count, labels="abcda"[:count])
    g = _build(tmp_path, body).groups[0]
    assert g.draft == {"code": "option_count", "detail": f"count:{count}"}


@pytest.mark.parametrize("labels", ["abdc", "aacd", "bcda", "dcba"])
def test_option_label_order(tmp_path, labels):
    g = _build(tmp_path, Y.directive(PLAIN_CLS) + Y.passage() + Y.options(0, labels=labels)).groups[0]
    assert g.draft == {"code": "label_unresolved", "detail": "option_labels"}


@pytest.mark.parametrize("sep,ok", [(" ", True), ("", False), (" ", False), (".", False)])
def test_character_after_the_label(tmp_path, sep, ok):
    opts = "".join(Y.option(i, mark="tab" if i == 0 else None, sep=sep if i == 1 else " ") for i in range(4))
    g = _build(tmp_path, Y.directive(PLAIN_CLS) + Y.passage() + opts).groups[0]
    assert (g.draft is None) == ok
    if not ok:
        assert _reasons(g) == ["label_unresolved:option_labels"]


def test_label_only_option_is_accepted(tmp_path):
    only = S.p(S.r(" "), S.r("<w:tab/>"), S.r("(" + Y.LETTERS[0] + ")"))
    opts = only + "".join(Y.option(i) for i in range(1, 4))
    g = _build(tmp_path, Y.directive(PLAIN_CLS) + Y.passage() + opts).groups[0]
    assert g.draft is None


@pytest.mark.parametrize("answer,kind,expect", [
    (None, "tab", "answer_marker:missing"),
    (1, "both", "answer_marker:ambiguous_kind"),
])
def test_answer_marker_drafts(tmp_path, answer, kind, expect):
    g = _build(tmp_path, Y.directive(PLAIN_CLS) + Y.passage() + Y.options(answer, kind)).groups[0]
    assert _reasons(g) == [expect]
    assert g.questions[0].marker is None


def test_multiple_markers(tmp_path):
    opts = "".join(Y.option(i, mark=("tab", "indent", None, "tab")[i]) for i in range(4))
    g = _build(tmp_path, Y.directive(PLAIN_CLS) + Y.passage() + opts).groups[0]
    assert _reasons(g) == ["answer_marker:multiple:3"]
    assert g.questions[0].marker is None


def test_marker_outside_option_is_a_v05_violation(tmp_path):
    body = (Y.directive(PLAIN_CLS) + S.p(S.r("<w:tab/>"), S.r("Indented by a tab.")) +
            S.p("Indented paragraph.", ppr='<w:ind w:firstLine="400"/>') + Y.options())
    s = _build(tmp_path, body)
    assert s.structure_violations == ({"rule": "V-05", "detail": "marker_outside_option",
                                       "paragraph_indices": (1, 2)},)
    assert s.groups[0].draft is None


def test_unknown_and_ambiguous_directive(tmp_path):
    body = (Y.unmatched_directive(1) + Y.passage() + Y.stem() + Y.options() +
            Y.ambiguous_directive(2) + Y.passage() + Y.options() + Y.passage("Between.") + Y.options())
    s = _build(tmp_path, body)
    g1, g2 = s.groups
    assert g1.directive_class is None and g1.draft == {"code": "parse_failure", "detail": "unknown_directive"}
    assert g2.directive_class is None and g2.draft == {"code": "parse_failure", "detail": "ambiguous_directive"}
    # no stem guess: every stem_index is None and no stem-dependent draft is produced
    for g in (g1, g2):
        assert all(q.stem_index is None for q in g.questions)
        assert not any(r["detail"] in ("missing_stem_label", "interleaved_text") for r in g.draft_reasons)
    assert "stem" not in s.roles
    assert g1.passage_indices == (g1.directive_index + 1, g1.directive_index + 2)


def test_no_group_start(tmp_path):
    body = Y.passage() + Y.empty() + Y.options()
    s = _build(tmp_path, body)
    assert s.groups == ()
    assert s.structure_violations == (
        {"rule": "V-02", "detail": "no_group_start", "paragraph_indices": ()},
        {"rule": "V-02", "detail": "text_before_first_directive", "paragraph_indices": (0, 2, 3, 4, 5)},
    )
    assert s.roles[:2] == ("passage", "empty") and s.roles[2:] == ("option",) * 4


def test_text_and_table_before_first_directive(tmp_path):
    body = Y.empty() + Y.passage() + S.tbl([[[S.p("Cell.")]]]) + Y.group(PLAIN_CLS)
    s = _build(tmp_path, body)
    assert s.structure_violations == (
        {"rule": "V-02", "detail": "text_before_first_directive", "paragraph_indices": (1, 2)},)
    assert s.roles[:3] == ("empty", "passage", "table")
    assert s.groups[0].paragraph_index_range[0] == 3 and s.groups[0].draft is None


def test_no_options_in_group_v03_lower_bound(tmp_path):
    s = _build(tmp_path, Y.directive(PLAIN_CLS) + Y.passage() + Y.passage() + Y.group(PLAIN_CLS, number_=2))
    g = s.groups[0]
    assert g.questions == () and g.draft == {"code": "option_count", "detail": "count:0"}
    assert g.passage_indices == (1, 2)
    assert s.groups[1].draft is None


def test_three_questions_are_structured_without_an_upper_bound(tmp_path):
    """V-03: the upper bound 2 is an observation (PU-14), not a rule; S2 records the count only."""
    body = Y.directive(STEM_CLS) + Y.passage()
    for k in range(1, 4):
        body += Y.number(k) + Y.stem() + Y.options()
    g = _build(tmp_path, body).groups[0]
    assert len(g.questions) == 3 and g.draft is None
    assert [q.question_ordinal for q in g.questions] == [1, 2, 3]


def test_stem_label_missing_and_stem_slot_holding_a_number(tmp_path):
    a = _build(tmp_path, Y.directive(STEM_CLS) + Y.passage() + Y.passage("No label here.") + Y.options()).groups[0]
    assert _reasons(a) == ["parse_failure:missing_stem_label"]
    assert a.questions[0].stem_index == 2
    b = _build(tmp_path, Y.directive(STEM_CLS) + Y.passage() + Y.stem() + Y.number(1) + Y.options()).groups[0]
    assert "parse_failure:missing_stem_label" in _reasons(b) and b.questions[0].stem_index is None


def test_interleaved_trailing_and_no_passage(tmp_path):
    inter = _build(tmp_path, Y.directive(PLAIN_CLS) + Y.passage() + Y.options() + Y.passage("Extra.") +
                   Y.options()).groups[0]
    assert _reasons(inter) == ["passage_link:interleaved_text"]
    assert inter.passage_indices == (1,)
    trail = _build(tmp_path, Y.group(PLAIN_CLS) + Y.empty() + Y.passage("After the options.")).groups[0]
    assert _reasons(trail) == ["parse_failure:trailing_text"]
    nop = _build(tmp_path, Y.directive(STEM_CLS) + Y.stem() + Y.options()).groups[0]
    assert _reasons(nop) == ["passage_link:no_passage"]


def test_table_in_group_is_draft_and_other_groups_continue(tmp_path):
    body = (Y.directive(PLAIN_CLS) + Y.passage() + S.tbl([[[S.p("A.")], [S.p("B.")]]]) + Y.options() +
            Y.group(PLAIN_CLS, number_=2))
    s = _build(tmp_path, body)
    g1, g2 = s.groups
    assert g1.draft == {"code": "unsupported_structure", "detail": "table"}
    assert s.roles[2] == s.roles[3] == "table"
    assert g2.draft is None


@pytest.mark.parametrize("brk,detail", [
    ("<w:br/>", "none"), ('<w:br w:type="textWrapping"/>', "text_wrapping"), ('<w:br w:type="page"/>', "page"),
    ('<w:br w:type="column"/>', "column"), ("<w:cr/>", "cr"),
])
def test_line_break_flags(tmp_path, brk, detail):
    body = Y.directive(PLAIN_CLS) + S.p(S.r("Two"), S.r(brk), S.r("parts")) + Y.options()
    g = _build(tmp_path, body).groups[0]
    assert _reasons(g) == [f"unsupported_structure:line_break_in_paragraph:{detail}"]


def test_sym_deletion_and_format_change_flags(tmp_path):
    body = (Y.directive(PLAIN_CLS) + S.p(S.r("Symbol"), S.r('<w:sym w:font="Wingdings" w:char="F04A"/>')) +
            S.p(S.r("Kept"), f"<w:del>{S.r('<w:delText>gone</w:delText>')}</w:del>") +
            S.p(S.r("Styled.", rpr='<w:b/><w:rPrChange w:id="1"><w:rPr/></w:rPrChange>')) + Y.options())
    g = _build(tmp_path, body).groups[0]
    assert _reasons(g) == ["unsupported_structure:unmapped_symbol", "unsupported_structure:tracked_deletion",
                           "unsupported_structure:tracked_format_change"]
    assert g.draft == {"code": "unsupported_structure", "detail": "unmapped_symbol"}


@pytest.mark.parametrize("before", [
    S.p(S.r("Kept"), f"<w:del>{S.r('<w:delText>gone</w:delText>')}</w:del>"),
    S.p(f"<w:del>{S.r('<w:delText>gone</w:delText>')}</w:del>"),
    S.p(S.r("Styled.", rpr='<w:b/><w:rPrChange w:id="1"><w:rPr/></w:rPrChange>')),
])
def test_tracked_change_before_first_directive_blocks(tmp_path, before):
    with pytest.raises(DocxBlockError) as ei:
        _build(tmp_path, before + Y.group(PLAIN_CLS))
    assert ei.value.full_code == "tracked_change_outside_group" and ei.value.paragraph_index == 0


def test_document_level_section_change_blocks(tmp_path):
    doc = S.document(Y.group(PLAIN_CLS)).replace(
        b"</w:body>", b'<w:sectPr><w:sectPrChange w:id="1"><w:sectPr/></w:sectPrChange></w:sectPr></w:body>')
    path = S.write(tmp_path, S.package(doc), "sect.docx")
    from pipeline.docx_package import open_package
    from pipeline.docx_parser import parse_package
    parsed = parse_package(open_package(path))
    with pytest.raises(DocxBlockError) as ei:
        build_structure(parsed, load_directive_config(Y.write_config(tmp_path)))
    assert ei.value.full_code == "tracked_change_outside_group" and ei.value.paragraph_index is None


def test_no_document_flag_without_tracked_change_passes(tmp_path):
    """Only tracked changes outside a group block; other flags before the first directive are V-02."""
    body = S.p(S.r("Two"), S.r("<w:br/>"), S.r("parts")) + Y.group(PLAIN_CLS)
    s = _build(tmp_path, body)
    assert s.structure_violations[0]["detail"] == "text_before_first_directive"


# ---------------------------------------------------------------------------------------------- priority

def test_priority_table_is_fixed():
    assert DRAFT_PRIORITY == (
        ("unsupported_structure", "table"), ("unsupported_structure", "line_break_in_paragraph"),
        ("unsupported_structure", "unmapped_symbol"), ("unsupported_structure", "tracked_deletion"),
        ("unsupported_structure", "tracked_format_change"), ("parse_failure", "unknown_directive"),
        ("parse_failure", "ambiguous_directive"), ("option_count", "count"),
        ("label_unresolved", "option_labels"), ("numbering_gap", "remnant"), ("passage_link", "no_passage"),
        ("passage_link", "interleaved_text"), ("parse_failure", "missing_stem_label"),
        ("parse_failure", "trailing_text"), ("answer_marker", "ambiguous_kind"), ("answer_marker", "multiple"),
        ("answer_marker", "missing"))
    schema = json.loads(Y.SCHEMA_FILE.read_text(encoding="utf-8"))
    enum = set(schema["$defs"]["draftReason"]["properties"]["code"]["enum"])
    assert {c for c, _ in DRAFT_PRIORITY} <= enum


def test_multiple_reasons_are_all_kept_in_priority_order(tmp_path):
    body = (Y.directive(STEM_CLS) + S.p(S.r("Two"), S.r("<w:br/>"), S.r("parts")) +
            S.tbl([[[S.p("Cell.")]]]) + Y.passage("No label.") +
            Y.options(None, count=3, labels="abc") + Y.number(5) + Y.stem() + Y.options(1, "both") +
            Y.passage("Tail."))
    g = _build(tmp_path, body).groups[0]
    assert _reasons(g) == [
        "unsupported_structure:table", "unsupported_structure:line_break_in_paragraph:none",
        "option_count:count:3", "numbering_gap:remnant:5", "parse_failure:missing_stem_label",
        "parse_failure:trailing_text", "answer_marker:ambiguous_kind", "answer_marker:missing"]
    assert g.draft == {"code": "unsupported_structure", "detail": "table"}


def test_reasons_are_deduplicated_and_details_follow_the_grammar(tmp_path):
    body = (Y.directive(PLAIN_CLS) + S.p(S.r("A"), S.r("<w:br/>"), S.r("B")) +
            S.p(S.r("C"), S.r("<w:br/>"), S.r("D")) + Y.options(None) + Y.passage("x") + Y.options(None))
    g = _build(tmp_path, body).groups[0]
    assert _reasons(g).count("unsupported_structure:line_break_in_paragraph:none") == 1
    assert _reasons(g).count("answer_marker:missing") == 1
    grammar = re.compile(r"[a-z][a-z0-9_]*(?::[a-z0-9_.:@-]{1,40})?")
    assert all(grammar.fullmatch(r["detail"]) for r in g.draft_reasons)


def test_internal_check_refuses_an_unknown_reason():
    with pytest.raises(DocxParserInternalError):
        ST._check_reason("parse_failure", "invented_reason", frozenset({"parse_failure"}))
    with pytest.raises(DocxParserInternalError):
        ST._check_reason("not_in_schema", "table", frozenset({"parse_failure"}))
    with pytest.raises(DocxParserInternalError):
        ST._check_reason("unsupported_structure", "Table", frozenset({"unsupported_structure"}))


# ===================================================================== determinism, leaks, writes, docnorm

def _full_body():
    return (Y.directive(STEM_CLS) + Y.passage(CANARY + " passage text.") + Y.number(1) + Y.stem(CANARY + "?") +
            Y.options(0) + Y.number(2) + Y.stem() + Y.options(2, "indent") + Y.group(PLAIN_CLS, number_=2) +
            Y.unmatched_directive(3) + Y.passage() + Y.options())


def test_deterministic_and_independent_of_zip_member_order(tmp_path):
    cfg = load_directive_config(Y.write_config(tmp_path))
    body = _full_body()
    parsed = Y.parsed(tmp_path, body)
    one = canonical_json(build_structure(parsed, cfg).to_dict())
    two = canonical_json(build_structure(Y.parsed(tmp_path, body), cfg).to_dict())
    assert one == two
    ents = list(reversed(S.package_entries(S.document(body))))
    path = S.write(tmp_path, S.zip_bytes(ents), "reordered.docx")
    from pipeline.docx_package import open_package
    from pipeline.docx_parser import parse_package
    three = canonical_json(build_structure(parse_package(open_package(path)), cfg).to_dict())
    assert three == one


def test_no_text_fragment_or_pattern_in_the_result(tmp_path, capsys, caplog):
    d = Y.config_dict()
    s = build_structure(Y.parsed(tmp_path, _full_body()), config_from_bytes(Y.config_bytes(d)))
    blob = json.dumps(s.to_dict()) + repr(s)
    for secret in (CANARY, *Y.LEAD, *Y.KEY, "passage text", "Passage"):
        assert secret not in blob
    out = capsys.readouterr()
    assert CANARY not in out.out + out.err and CANARY not in caplog.text
    assert "verified" not in blob


def test_block_and_internal_errors_hold_no_text(tmp_path):
    before = S.p(S.r(CANARY), f"<w:del>{S.r('<w:delText>' + CANARY + '</w:delText>')}</w:del>")
    with pytest.raises(DocxBlockError) as ei:
        _build(tmp_path, before + Y.group(PLAIN_CLS))
    text = str(ei.value) + "".join(traceback.format_exception(ei.value))
    assert CANARY not in text and str(tmp_path) not in text


def test_no_writes_and_inputs_unchanged(tmp_path):
    cfg_path = Y.write_config(tmp_path)
    docx = S.write(tmp_path, S.package(S.document(_full_body())), "input.docx")

    def snap():
        return sorted((p.relative_to(tmp_path).as_posix(), p.stat().st_mtime_ns, p.stat().st_size,
                       hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else "")
                      for p in tmp_path.rglob("*"))

    before = snap()
    from pipeline.docx_package import open_package
    from pipeline.docx_parser import parse_package
    build_structure(parse_package(open_package(docx)), load_directive_config(cfg_path))
    with pytest.raises(DocxConfigError):
        load_directive_config(tmp_path / "absent.json")
    assert snap() == before


def test_structure_does_not_call_docnorm(tmp_path, monkeypatch):
    parsed = Y.parsed(tmp_path, _full_body())
    cfg = load_directive_config(Y.write_config(tmp_path))
    calls = []
    monkeypatch.setattr(docnorm_mod, "normalize", lambda *a, **k: calls.append(1))
    monkeypatch.setattr(docnorm_mod, "document_fingerprint", lambda *a, **k: calls.append(1))
    build_structure(parsed, cfg)
    assert calls == []


def test_self_check_matches_docnorm_census(tmp_path):
    """V-05 paragraphs = docnorm anomalies and marked option paragraphs = docnorm markers; a tampered census
    is an internal error."""
    body = (Y.directive(PLAIN_CLS) + S.p(S.r("<w:tab/>"), S.r("Odd.")) + Y.options(0) + Y.options(1, "indent"))
    parsed = Y.parsed(tmp_path, body)
    cfg = load_directive_config(Y.write_config(tmp_path))
    s = build_structure(parsed, cfg)
    assert len(s.structure_violations[0]["paragraph_indices"]) == parsed.docnorm_census["anomalies"] == 1
    assert parsed.docnorm_census["markers"] == 2
    import dataclasses
    bad = dataclasses.replace(parsed, docnorm_census=dict(parsed.docnorm_census, markers=3))
    with pytest.raises(DocxParserInternalError) as ei:
        build_structure(bad, cfg)
    assert ei.value.code == "marker_mismatch"
    bad = dataclasses.replace(parsed, docnorm_census=dict(parsed.docnorm_census, anomalies=0))
    with pytest.raises(DocxParserInternalError) as ei:
        build_structure(bad, cfg)
    assert ei.value.code == "anomaly_mismatch"


def test_bad_inputs_are_internal_errors(tmp_path):
    with pytest.raises(DocxParserInternalError):
        build_structure({"paragraphs": []}, load_directive_config(Y.write_config(tmp_path)))
    with pytest.raises(DocxParserInternalError):
        build_structure(Y.parsed(tmp_path, Y.group(PLAIN_CLS)), {"schema": CONFIG_SCHEMA})


def test_source_holds_no_class_behaviour_or_data_phrases():
    """L-5 review aid: the module names no directive class and no invented test word."""
    src = (ST.__file__ and open(ST.__file__, encoding="utf-8").read())
    for c in Y.CLASSES:
        assert c not in src
    for w in (*Y.LEAD, *Y.KEY):
        assert w not in src
    assert "verified" not in src.replace("validated", "")
