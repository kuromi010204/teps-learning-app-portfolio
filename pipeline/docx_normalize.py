"""DOCX parser S3: normalisation (DOCX_PARSER_SPEC_REV6_7_DRAFT_REV1 §17; S3 rules of revision 6.6/6.7).

Input: S1 `ParsedDocument`, S2 `StructuredDocument`, a class profile (§17.2) and a `source_id`.
Output: `NormalizedDocument` (§17.8). Reads one profile file at most; writes nothing; no document text in any
exception message. S1/S2 code, docnorm, Schema 2.3, Registry v2 and `docx_not_belong` are imported read-only.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field

from contracts import docnorm
from pipeline.docx_not_belong import reconstruct_method_a
from pipeline.docx_package import DocxParserInternalError, PackageLimits, _read_input
from pipeline.docx_parser import ParsedDocument
from pipeline.docx_registry import make_docx_key
from pipeline.docx_structure import StructuredDocument, _schema_enums
from pipeline.s4_registry import item_content_fingerprint, norm_text, text_fp, validate_source_id
from pipeline.s4_staging import provenance_problems

__all__ = ["PROFILE_SCHEMA", "PROFILE_MAX_BYTES", "S3_PRIORITY", "WS_ASCII_R1", "WS_LF", "WS_CR",
           "WS_XML_FORBIDDEN", "WS_NON_ASCII", "WS_ALL", "ClassProfile", "DocxProfileError", "NormalizedGroup",
           "NormalizedDocument", "load_class_profile", "profile_from_bytes", "normalize_groups"]

PROFILE_SCHEMA = "teps-docx-class-profile/1"
PROFILE_MAX_BYTES = 64 * 1024
BLANK_VALUES = ("one", "none")
OPTION_VALUES = ("own", "from_passage_labels", "own_checked_against_labels")

# §17.6.1: Unicode White_Space (25), explicit constants. Python whitespace predicates and regex whitespace classes are never used for decisions.
WS_ASCII_R1 = frozenset(" \u0009")
WS_LF = frozenset("\u000a")
WS_CR = frozenset("\u000d")
WS_XML_FORBIDDEN = frozenset("\u000b\u000c")
WS_NON_ASCII = frozenset("\u0085            "
                         "     　")
WS_ALL = WS_ASCII_R1 | WS_LF | WS_CR | WS_XML_FORBIDDEN | WS_NON_ASCII

# §17.9: S3 draft priorities (18-26), (code, first word of detail). Order inside 18 is by detail string.
S3_PRIORITY = (
    ("label_unresolved", ("d05_multiple_questions", "d05_precondition", "d05_texted_options",
                          "d06_multiple_questions", "d06_precondition")),
    ("label_unresolved", ("d06_sentence_mismatch",)),
    ("label_unresolved", ("empty_option",)),
    ("blank_count", ("count", "short_run", "wrong_class", "in_option")),
    ("numbering_gap", ("remnant",)),
    ("unsupported_structure", ("tab_in_text",)),
    ("unsupported_structure", ("edge_whitespace",)),
    ("unsupported_structure", ("text_line_break",)),
    ("unsupported_structure", ("control_character",)),
)
_BLOCKING = {("label_unresolved", "d05_multiple_questions"), ("label_unresolved", "d06_multiple_questions"),
             ("label_unresolved", "d05_texted_options"), ("unsupported_structure", "text_line_break")}
_DETAIL = re.compile(r"[a-z][a-z0-9_]*(?::[a-z0-9_.:@-]{1,40})?")
_LABELS = ("a", "b", "c", "d")
_PROFILE_SUBS = re.compile(r"[a-z_]+(?::[a-z_]+)?")


# ------------------------------------------------------------------------------------------------- profile

class DocxProfileError(Exception):
    """The class profile is refused (§17.2). Message = `profile_invalid:<sub>` only."""

    def __init__(self, sub: str):
        self.code = f"profile_invalid:{sub}" if _PROFILE_SUBS.fullmatch(sub) else "profile_invalid:unsafe_code"
        super().__init__(self.code)


@dataclass(frozen=True)
class ClassProfile:
    schema: str
    profile_sha256: str
    classes: tuple = field(repr=False)          # ((directive_class, blank, options), ...) sorted by class

    def of(self, directive_class: str) -> tuple[str, str]:
        for c, b, o in self.classes:
            if c == directive_class:
                return b, o
        raise DocxParserInternalError("profile_class")


class _Dup(Exception):
    pass


def _no_dup(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise _Dup()
        out[k] = v
    return out


def _no_const(_name):
    raise ValueError("constant")


def profile_from_bytes(data: bytes) -> ClassProfile:
    if not isinstance(data, (bytes, bytearray)):
        raise DocxProfileError("input:not_bytes")
    data = bytes(data)
    if len(data) > PROFILE_MAX_BYTES:
        raise DocxProfileError("too_large")
    if data.startswith(b"\xef\xbb\xbf"):
        raise DocxProfileError("encoding")
    try:
        text = data.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        raise DocxProfileError("encoding") from None
    try:
        obj = json.loads(text, object_pairs_hook=_no_dup, parse_constant=_no_const)
    except _Dup:
        raise DocxProfileError("duplicate_key") from None
    except Exception:
        raise DocxProfileError("json") from None
    if not isinstance(obj, dict):
        raise DocxProfileError("json")
    if set(obj) != {"schema", "classes"}:
        raise DocxProfileError("keys")
    if obj["schema"] != PROFILE_SCHEMA:
        raise DocxProfileError("schema")
    enum, _ = _schema_enums()
    items = obj["classes"]
    if not isinstance(items, list) or len(items) != len(enum):
        raise DocxProfileError("classes")
    seen = {}
    for it in items:
        if not isinstance(it, dict) or set(it) != {"directive_class", "blank", "options"}:
            raise DocxProfileError("classes")
        name = it["directive_class"]
        if not isinstance(name, str) or name not in enum or name in seen:
            raise DocxProfileError("classes")
        if it["blank"] not in BLANK_VALUES or not isinstance(it["blank"], str):
            raise DocxProfileError("blank")
        if it["options"] not in OPTION_VALUES or not isinstance(it["options"], str):
            raise DocxProfileError("options")
        seen[name] = (it["blank"], it["options"])
    if set(seen) != set(enum):
        raise DocxProfileError("classes")
    return ClassProfile(PROFILE_SCHEMA, hashlib.sha256(data).hexdigest(),
                        tuple((n, seen[n][0], seen[n][1]) for n in sorted(seen)))


def load_class_profile(path) -> ClassProfile:
    """Reads the profile once with the S1 safe reader (no link, no reparse point, regular file, stable)."""
    from pipeline.docx_package import DocxBlockError
    try:
        data = _read_input(path, PackageLimits(max_input_bytes=PROFILE_MAX_BYTES))
    except DocxBlockError as e:
        d = e.detail or ""
        if d == "file_too_large" or e.code.endswith("file_too_large"):
            raise DocxProfileError("too_large") from None
        sub = d.split(":", 1)[1] if d.startswith("input:") else "input"
        raise DocxProfileError(f"input:{sub}" if sub != "input" else "input") from None
    except OSError:
        raise DocxProfileError("input:unreadable") from None
    return profile_from_bytes(data)


# ------------------------------------------------------------------------------------------------- output

@dataclass(frozen=True)
class NormalizedGroup:
    group_ordinal: int
    paragraph_index_range: tuple[int, int]
    directive_class: str | None
    group_fingerprint: str
    draft: dict | None
    draft_reasons: tuple
    passage: dict | None
    questions: tuple

    def to_dict(self) -> dict:
        return {"group_ordinal": self.group_ordinal, "paragraph_index_range": list(self.paragraph_index_range),
                "directive_class": self.directive_class, "group_fingerprint": self.group_fingerprint,
                "draft": None if self.draft is None else dict(self.draft),
                "draft_reasons": [dict(r) for r in self.draft_reasons],
                "passage": self.passage, "questions": list(self.questions)}


@dataclass(frozen=True)
class NormalizedDocument:
    profile_sha256: str
    config_sha256: str
    document_fingerprint: str
    paragraph_count: int
    groups: tuple

    def to_dict(self) -> dict:
        return {"profile_sha256": self.profile_sha256, "config_sha256": self.config_sha256,
                "document_fingerprint": self.document_fingerprint, "paragraph_count": self.paragraph_count,
                "groups": [g.to_dict() for g in self.groups]}


# ------------------------------------------------------------------------------------------ block partition

_CONT = re.compile(r"tbl:\d+|tr:\d+|tc:\d+")


def _partition_blocks(parsed: ParsedDocument, sdoc: StructuredDocument) -> dict[int, list[dict]]:
    """§17.3 B-1…B-5. Returns {group_ordinal: [blocks]}; raises DocxParserInternalError on any mismatch."""
    paras = parsed.paragraphs
    for i, p in enumerate(paras):
        if p.index != i:
            raise DocxParserInternalError("table_container")
        c = tuple(p.container)
        in_t = "in_table" in p.flags
        if in_t != (len(c) > 1):
            raise DocxParserInternalError("table_container")
        if len(c) > 1:
            rest = c[1:]
            if c[0] != "body" or len(rest) % 3:
                raise DocxParserInternalError("table_container")
            for k in range(0, len(rest), 3):
                t, r, cc = rest[k:k + 3]
                if not (re.fullmatch(r"tbl:\d+", t) and re.fullmatch(r"tr:\d+", r) and re.fullmatch(r"tc:\d+", cc)):
                    raise DocxParserInternalError("table_container")
        elif c != ("body",):
            raise DocxParserInternalError("table_container")
    body = [p for p in paras if tuple(p.container) == ("body",)]
    blocks = list(parsed.blocks)
    pblocks = [(k, b) for k, b in enumerate(blocks) if isinstance(b, dict) and b.get("kind") == "paragraph"]
    if len(pblocks) != len(body):                                                     # B-1
        raise DocxParserInternalError("block_paragraph_map")
    pos_of_para: dict[int, int] = {}
    for (k, b), p in zip(pblocks, body):
        runs = b.get("runs")
        if not isinstance(runs, list) or "".join(r.get("text", "") for r in runs) != p.raw_text \
                or b.get("first_line_indent") != p.props.get("first_line_indent"):
            raise DocxParserInternalError("block_paragraph_map")
        pos_of_para[p.index] = k
    for k, b in enumerate(blocks):                                                    # B-3
        if not isinstance(b, dict) or b.get("kind") not in ("paragraph", "table"):
            raise DocxParserInternalError("table_block_order")
        if b["kind"] == "table":
            if set(b) != {"kind", "rows", "cols"} or type(b["rows"]) is not int or type(b["cols"]) is not int \
                    or b["rows"] < 1 or b["cols"] < 1:
                raise DocxParserInternalError("table_block_order")
    order = [pos_of_para[p.index] for p in body]
    if order != sorted(order):
        raise DocxParserInternalError("table_block_order")
    for a, b in zip(body, body[1:]):
        if any("in_table" in q.flags for q in paras[a.index + 1:b.index]):
            if not any(blocks[x].get("kind") == "table" for x in range(pos_of_para[a.index] + 1, pos_of_para[b.index])):
                raise DocxParserInternalError("table_block_order")
    starts = []
    for g in sdoc.groups:
        if g.directive_index not in pos_of_para:
            raise DocxParserInternalError("block_partition")
        starts.append((g.group_ordinal, pos_of_para[g.directive_index]))
    pre = blocks[:starts[0][1]] if starts else list(blocks)
    parts: dict[int, list[dict]] = {}
    for n, (go, s) in enumerate(starts):
        e = starts[n + 1][1] if n + 1 < len(starts) else len(blocks)
        parts[go] = blocks[s:e]
    tables = sum(1 for b in blocks if b["kind"] == "table")                            # B-4
    if tables != sum(1 for b in pre if b["kind"] == "table") + \
            sum(1 for v in parts.values() for b in v if b["kind"] == "table"):
        raise DocxParserInternalError("table_block_lost")
    joined = list(pre) + [b for go, _ in starts for b in parts[go]]                    # B-5
    if joined != blocks or docnorm.document_fingerprint({"blocks": blocks}) != parsed.document_fingerprint:
        raise DocxParserInternalError("block_partition")
    return parts


# ------------------------------------------------------------------------------------- paragraph analysis

_Q_LABEL = re.compile(r"Q[.:] ?")


def _r1_fragment(raw: str, start: int, end: int) -> tuple[int, int]:
    """Trim WS_ASCII_R1 from both ends of raw[start:end]."""
    while start < end and raw[start] in WS_ASCII_R1:
        start += 1
    while end > start and raw[end - 1] in WS_ASCII_R1:
        end -= 1
    return start, end


@dataclass
class _Para:
    """One analysed paragraph: excluded token ranges, the fragment [fs, fe), unrecorded positions, reasons."""
    index: int
    raw: str
    excluded: list = field(default_factory=list)      # (a, b, reason)
    label_span: tuple | None = None                   # option label char (a, b)
    fs: int = 0
    fe: int = 0
    reasons: list = field(default_factory=list)       # (code, detail)
    dx01: bool = False

    @property
    def fragment(self) -> str:
        return self.raw[self.fs:self.fe]


def _fragment_checks(p: _Para, *, option: bool) -> None:
    """S3-D9/D10 edges, S3-D12 inner U+000D, S3-D7 inner Tab (options only)."""
    frag = p.fragment
    if not frag:
        return
    if frag[0] in WS_NON_ASCII or frag[0] in WS_CR or frag[-1] in WS_NON_ASCII or frag[-1] in WS_CR:
        p.reasons.append(("unsupported_structure", "edge_whitespace"))
    inner = frag[1:-1] if len(frag) > 2 else ""
    if "\r" in inner:
        p.reasons.append(("unsupported_structure", "control_character"))
    if option and "\t" in inner:
        p.reasons.append(("unsupported_structure", "tab_in_text"))


def _head_ws(raw: str, i: int) -> int:
    while i < len(raw) and raw[i] in WS_ASCII_R1:
        i += 1
    return i


def _analyse_option(raw: str, idx: int, slot: int) -> _Para:
    p = _Para(idx, raw)
    i = _head_ws(raw, 0)
    if not raw.startswith(f"({_LABELS[slot - 1]})", i):
        raise DocxParserInternalError("option_shape")
    p.excluded.append((0, i + 1, "label_token"))
    p.label_span = (i + 1, i + 2)
    j = i + 3
    if j < len(raw) and raw[j] == " ":
        j += 1
    p.excluded.append((i + 2, j, "label_token"))
    p.fs, p.fe = _r1_fragment(raw, j, len(raw))
    return p


def _analyse_text(raw: str, idx: int, *, number: int | None = None, q_labels: bool = False,
                  first_passage: bool = False) -> _Para:
    """Stem (`number`/`q_labels`) or passage paragraph (`first_passage`: a leading Q label is removed)."""
    p = _Para(idx, raw)
    i = _head_ws(raw, 0)
    if number is not None:
        m = re.compile(r"([0-9]{1,2})\.(?: |(?=Q[.:]))").match(raw, i)
        if m:
            n = int(m.group(1))
            if n != number:
                p.reasons.append(("numbering_gap", f"remnant:{n}"))
            p.excluded.append((m.start(), m.end(), "number_remnant"))
            i = _head_ws(raw, m.end())
    if q_labels or first_passage:
        labels = 0
        while True:
            m = _Q_LABEL.match(raw, i)
            if not m:
                break
            p.excluded.append((m.start(), m.end(), "question_label"))
            labels += 1
            i = _head_ws(raw, m.end())
            if first_passage:
                break
        if labels > 1:
            p.dx01 = True
    p.fs, p.fe = _r1_fragment(raw, i, len(raw))
    if not q_labels and _Q_LABEL.match(raw, p.fs):
        p.dx01 = True                                              # S3-D3: a Q label left in the passage
    return p


_UNDERSCORE = re.compile(r"_+")


def _underscore_runs(text: str, offset: int) -> list[tuple[int, int]]:
    return [(m.start() + offset, m.end() + offset) for m in _UNDERSCORE.finditer(text)]


# ------------------------------------------------------------------------------------------- span builder

class _Field:
    def __init__(self):
        self.text: list[str] = []
        self.spans: list[dict] = []
        self.pos = 0

    def para(self, p: int, a: int, b: int, raw: str, derived: bool = False):
        if b <= a:
            return
        s = raw[a:b]
        sp = {"span": [self.pos, self.pos + len(s)], "src": "para", "para": p, "chars": [a, b]}
        if derived:
            sp["derived"] = "passage_sentence"
        self.spans.append(sp)
        self.text.append(s)
        self.pos += len(s)

    def gen(self, kind: str, s: str, evidence: dict | None = None):
        sp = {"span": [self.pos, self.pos + len(s)], "src": "generated", "generated_by": kind}
        if evidence is not None:
            sp["evidence"] = evidence
        self.spans.append(sp)
        self.text.append(s)
        self.pos += len(s)

    def value(self) -> str:
        return "".join(self.text)


def _emit_fragment(f: _Field, p: _Para, inner: list[tuple[int, int, str]], excluded: list) -> None:
    """Copy the fragment, replacing inner tokens (blank runs, sentence labels) by generated spans."""
    pos = p.fs
    for a, b, kind in sorted(inner):
        f.para(p.index, pos, a, p.raw)
        if kind == "blank":
            f.gen("blank_marker", "[[BLANK]]", {"blank_line": {"para": p.index, "chars": [a, b]}})
            excluded.append({"para": p.index, "chars": [a, b], "reason": "underscore_token"})
        else:
            f.gen("sentence_label", f"[[{kind}]]")
            excluded.append({"para": p.index, "chars": [a, b], "reason": "label_token"})
        pos = b
    f.para(p.index, pos, p.fe, p.raw)


# ---------------------------------------------------------------------------------------------- reasons

def _rank(code: str, detail: str) -> tuple[int, str]:
    head = detail.split(":", 1)[0]
    for n, (c, words) in enumerate(S3_PRIORITY):
        if c == code and head in words:
            return 18 + n, detail
    raise DocxParserInternalError("draft_reason")


def _collect(reasons, codes: frozenset[str]) -> tuple:
    uniq = {}
    for code, detail in reasons:
        if code not in codes or not isinstance(detail, str) or not _DETAIL.fullmatch(detail):
            raise DocxParserInternalError("draft_reason")
        uniq[(code, detail)] = True
    return tuple({"code": c, "detail": d} for c, d in sorted(uniq, key=lambda x: _rank(*x)))


# -------------------------------------------------------------------------------------------- Method A

def _method_a_inputs(q, opts_raw: list[str]) -> list[bool]:
    """R-4 marker source check (§17.7); raises method_a_input."""
    m = q.marker
    if m is None or not isinstance(m, dict) or m.get("paragraph_index") not in q.option_indices:
        raise DocxParserInternalError("method_a_input")
    markers = [oi == m["paragraph_index"] for oi in q.option_indices]
    if not isinstance(markers, list) or len(markers) != 4 or not all(type(x) is bool for x in markers) \
            or sum(markers) != 1:
        raise DocxParserInternalError("method_a_input")
    return markers


def _check_result(res, passage_indices, raw_of, answer_slot: int) -> None:
    """Common return-contract check (U-2)."""
    def bad():
        raise DocxParserInternalError("method_a_result")
    if not isinstance(res, dict) or type(res.get("ok")) is not bool:
        bad()
    if res["ok"] is False:
        if res.get("draft") != "label_unresolved" or not isinstance(res.get("detail"), str):
            bad()
        return
    tp = res.get("token_paragraph")
    if type(tp) is not int or tp not in passage_indices or not isinstance(res.get("passage_text"), str):
        bad()
    if type(res.get("answer_slot")) is not int or not 1 <= res["answer_slot"] <= 4 or res["answer_slot"] != answer_slot:
        bad()
    opts = res.get("options")
    if not isinstance(opts, list) or len(opts) != 4:
        bad()
    raw = raw_of(tp)
    for k, o in enumerate(opts):
        if not isinstance(o, dict):
            bad()
        if type(o.get("slot")) is not int or o["slot"] != k + 1 or o.get("label") != _LABELS[k]:
            bad()
        if not isinstance(o.get("text"), str) or not o["text"] or type(o.get("para")) is not int or o["para"] != tp:
            bad()
        ch = o.get("chars")
        if not isinstance(ch, list) or len(ch) != 2 or not all(type(x) is int for x in ch):
            bad()
        a, b = ch
        if not 0 <= a < b <= len(raw) or raw[a:b] != o["text"]:
            bad()


def _label_positions(raw: str, opts: list[dict], passage_text: str) -> list[tuple[int, int, str]]:
    """§17.7 'passage sentence label position', no regex; checked against `passage_text`."""
    out = []
    prev_end = 0
    for o in opts:
        tok = f"({o['label']})"
        a = o["chars"][0]
        k = raw.rfind(tok, prev_end, a)
        if k < 0 or k + 3 >= a or any(ch not in WS_ALL for ch in raw[k + 3:a]):
            raise DocxParserInternalError("method_a_result")
        out.append((k, k + 3, o["label"]))
        prev_end = o["chars"][1]
    rebuilt, pos = [], 0
    for a, b, lab in out:
        rebuilt.append(raw[pos:a] + f"[[{lab}]]")
        pos = b
    rebuilt.append(raw[pos:])
    if "".join(rebuilt) != passage_text:
        raise DocxParserInternalError("method_a_result")
    return out


# ------------------------------------------------------------------------------------------- main entry

def normalize_groups(parsed: ParsedDocument, sdoc: StructuredDocument, profile: ClassProfile,
                     source_id: str) -> NormalizedDocument:
    if not isinstance(parsed, ParsedDocument) or not isinstance(sdoc, StructuredDocument) \
            or not isinstance(profile, ClassProfile):
        raise DocxParserInternalError("bad_input")
    validate_source_id(source_id)
    if sdoc.paragraph_count != parsed.paragraph_count:
        raise DocxParserInternalError("bad_input")
    enum, codes = _schema_enums()
    if "not_belong" not in enum:
        raise DocxParserInternalError("question_type")
    parts = _partition_blocks(parsed, sdoc)
    out = []
    for g in sdoc.groups:
        try:
            gfp = docnorm.document_fingerprint({"blocks": parts[g.group_ordinal]})
        except Exception:
            raise DocxParserInternalError("group_fingerprint") from None
        if g.draft is not None:
            out.append(NormalizedGroup(g.group_ordinal, tuple(g.paragraph_index_range), g.directive_class, gfp,
                                       dict(g.draft), tuple(dict(r) for r in g.draft_reasons), None, ()))
            continue
        out.append(_group(parsed, g, profile, source_id, gfp, codes))
    return NormalizedDocument(profile.profile_sha256, sdoc.config_sha256, parsed.document_fingerprint,
                              parsed.paragraph_count, tuple(out))


def _group(parsed: ParsedDocument, g, profile: ClassProfile, source_id: str, gfp: str, codes) -> NormalizedGroup:
    paras = parsed.paragraphs
    a, b = g.paragraph_index_range
    raw = {i: paras[i].raw_text for i in range(a, b)}
    blank_mode, opt_mode = profile.of(g.directive_class)
    reasons: list[tuple[str, str]] = []
    nonempty = [i for i in range(a, b) if "empty" not in paras[i].flags and "in_table" not in paras[i].flags]

    # A. input-based judgments
    if any("\n" in raw[i] for i in nonempty):                                        # S3-D11
        reasons.append(("unsupported_structure", "text_line_break"))
    nq = len(g.questions)
    if opt_mode == "from_passage_labels" and nq != 1:
        reasons.append(("label_unresolved", "d05_multiple_questions"))
    if opt_mode == "own_checked_against_labels" and nq != 1:
        reasons.append(("label_unresolved", "d06_multiple_questions"))
    stemless = all(q.stem_index is None for q in g.questions)

    passage = []
    for n, i in enumerate(g.passage_indices):
        p = _analyse_text(raw[i], i, first_passage=(n == 0 and stemless))
        _fragment_checks(p, option=False)
        passage.append(p)
    qinfo = []
    for q in g.questions:
        if len(q.option_indices) != 4:
            raise DocxParserInternalError("option_shape")
        stem = None
        if q.stem_index is not None:
            stem = _analyse_text(raw[q.stem_index], q.stem_index, number=q.question_ordinal, q_labels=True)
            _fragment_checks(stem, option=False)
        opts = [_analyse_option(raw[oi], oi, k + 1) for k, oi in enumerate(q.option_indices)]
        label_only = [o.fe == o.fs for o in opts]
        if opt_mode == "from_passage_labels" and not all(label_only):
            reasons.append(("label_unresolved", "d05_texted_options"))
        for o, lo in zip(opts, label_only):
            if opt_mode == "from_passage_labels" and lo:
                continue                                    # label-only: no own-text judgments (S3-D6)
            if lo:
                reasons.append(("label_unresolved", "empty_option"))
            _fragment_checks(o, option=True)
        qinfo.append((q, stem, opts, label_only))
    for p in passage + [s for _, s, _, _ in qinfo if s is not None] + [o for _, _, os_, _ in qinfo for o in os_]:
        reasons.extend(p.reasons)

    # blank (§17.2, ARCH §7.6)
    pass_runs = [(p, r) for p in passage for r in _underscore_runs(p.fragment, p.fs)]
    other_runs = []
    for q, stem, opts, lo in qinfo:
        if stem is not None:
            other_runs += [("stem", stem, r) for r in _underscore_runs(stem.fragment, stem.fs)]
        for o, l in zip(opts, lo):
            other_runs += [("option", o, r) for r in _underscore_runs(o.fragment, o.fs)]
    if any(r[1] - r[0] < 4 for _, r in pass_runs) or any(r[1] - r[0] < 4 for _, _, r in other_runs):
        reasons.append(("blank_count", "short_run"))
    long_pass = [(p, r) for p, r in pass_runs if r[1] - r[0] >= 4]
    if any(kind == "option" and r[1] - r[0] >= 4 for kind, _, r in other_runs):
        reasons.append(("blank_count", "in_option"))
    long_stem = [r for kind, _, r in other_runs if kind == "stem" and r[1] - r[0] >= 4]
    if blank_mode == "none" and (long_pass or long_stem):
        reasons.append(("blank_count", "wrong_class"))
    if blank_mode == "one" and len(long_pass) + len(long_stem) != 1:
        reasons.append(("blank_count", f"count:{len(long_pass) + len(long_stem)}"))

    # B–D. Method A
    method = None
    if opt_mode in ("from_passage_labels", "own_checked_against_labels") and nq == 1 \
            and not any(r in _BLOCKING for r in reasons):
        q, stem, opts, lo = qinfo[0]
        if opt_mode == "from_passage_labels" and not all(lo):
            raise DocxParserInternalError("method_a_input")
        markers = _method_a_inputs(q, [raw[oi] for oi in q.option_indices])                  # C
        option_args = [raw[oi] for oi in q.option_indices] if opt_mode == "from_passage_labels" \
            else [f"({x})" for x in _LABELS]
        try:
            res = reconstruct_method_a({i: raw[i] for i in g.passage_indices}, option_args, markers)
        except Exception:
            raise DocxParserInternalError("method_a_call") from None
        _check_result(res, set(g.passage_indices), lambda i: raw[i], markers.index(True) + 1)
        tag = "d05" if opt_mode == "from_passage_labels" else "d06"
        if res["ok"] is False:
            reasons.append(("label_unresolved", f"{tag}_precondition"))
        else:
            labels = _label_positions(raw[res["token_paragraph"]], res["options"], res["passage_text"])
            method = (opt_mode, res, labels)
            if opt_mode == "from_passage_labels":
                if any("\t" in o["text"] for o in res["options"]):
                    reasons.append(("unsupported_structure", "tab_in_text"))
            else:
                for o, mine in zip(res["options"], opts):
                    if norm_text(mine.fragment) != norm_text(o["text"]):
                        reasons.append(("label_unresolved", f"d06_sentence_mismatch:{o['label']}"))

    draft_reasons = _collect(reasons, codes)
    if draft_reasons:
        return NormalizedGroup(g.group_ordinal, (a, b), g.directive_class, gfp, dict(draft_reasons[0]),
                               draft_reasons, None, ())
    return _records(parsed, g, source_id, gfp, passage, qinfo, method, long_pass, long_stem)


# ------------------------------------------------------------------------------------------------ records

def _source_ref(parsed: ParsedDocument, g, gfp: str) -> dict:
    a, b = g.paragraph_index_range
    conts = sorted({"/".join(parsed.paragraphs[i].container) for i in range(a, b)})
    return {"format": "docx", "normalization": "docnorm/1", "document_fingerprint": parsed.document_fingerprint,
            "group_fingerprint": gfp, "paragraph_count": parsed.paragraph_count,
            "paragraph_index_range": [a, b], "containers": conts, "group_ordinal": g.group_ordinal,
            "directive_class": g.directive_class, "parser_version": parsed.parser_version}


def _checks_for(parsed: ParsedDocument, touched: set[int], dx01: bool) -> list[dict]:
    out = []
    if dx01:
        out.append({"check_id": "DX01", "category": "structure", "result": "warn", "detail": "question_label"})
    flags = set()
    for i in touched:
        flags |= set(parsed.paragraphs[i].flags)
    comments = any(f.get("code") == "comment_present" and f.get("paragraph_index") in touched
                   for f in parsed.findings) or "comment" in flags
    if comments:
        out.append({"check_id": "DX04", "category": "structure", "result": "warn", "detail": "comment"})
    if flags & {"soft_hyphen", "no_break_hyphen"}:
        out.append({"check_id": "DX05", "category": "text_fidelity", "result": "warn", "detail": "hyphen"})
    return out


def _touched(fields: dict, excluded: list) -> set[int]:
    s = {sp["para"] for spans in fields.values() for sp in spans if sp["src"] == "para" and "derived" not in sp}
    return s | {x["para"] for x in excluded}


def _records(parsed, g, source_id, gfp, passage, qinfo, method, long_pass, long_stem) -> NormalizedGroup:
    a, b = g.paragraph_index_range
    raw = lambda i: parsed.paragraphs[i].raw_text
    blank_at = {}
    for p, r in long_pass:
        blank_at.setdefault(p.index, []).append((r[0], r[1], "blank"))
    label_at = {}
    if method is not None:
        tp = method[1]["token_paragraph"]
        label_at[tp] = [(x, y, lab) for x, y, lab in method[2]]
    # passage record
    excluded = [{"para": g.directive_index, "chars": [0, len(raw(g.directive_index))], "reason": "directive"}]
    f = _Field()
    first = True
    dx01 = False
    allowed: dict[int, set[int]] = {g.directive_index: set()}
    for p in passage:
        for x, y, why in p.excluded:
            if y > x:
                excluded.append({"para": p.index, "chars": [x, y], "reason": why})
        dx01 |= p.dx01
        inner = blank_at.get(p.index, []) + label_at.get(p.index, [])
        for x, y, _ in inner:
            if not (p.fs <= x < y <= p.fe):
                raise DocxParserInternalError("token_outside_fragment")
        allowed[p.index] = _unrecorded(p)
        if p.fe <= p.fs:
            continue
        if not first:
            f.gen("paragraph_break", "\n")
        first = False
        _emit_fragment(f, p, inner, excluded)
    pfields = {"text": f.spans}
    pitem = {"kind": "reading_passage", "format": "other", "text": f.value()}
    pchecks = _checks_for(parsed, _touched(pfields, excluded) - {g.directive_index}, dx01)
    passage_rec = {"item_key": make_docx_key("rp", source_id, g.group_ordinal), "item": pitem,
                   "provenance": {"status": "complete", "fields": pfields, "excluded": excluded},
                   "source_ref": _source_ref(parsed, g, gfp), "checks": pchecks,
                   "requires_human_review": any(c["result"] == "warn" for c in pchecks),
                   "content_fingerprint": item_content_fingerprint(pitem)}
    questions = []
    d05 = method is not None and method[0] == "from_passage_labels"
    qtype = "irrelevant_sentence" if g.directive_class == "not_belong" else "other"
    for q, stem, opts, lo in qinfo:
        qex, fields = [], {}
        sf = _Field()
        sdx = False
        if stem is not None:
            for x, y, why in stem.excluded:
                if y > x:
                    qex.append({"para": stem.index, "chars": [x, y], "reason": why})
            sf.para(stem.index, stem.fs, stem.fe, stem.raw)
            sdx = stem.dx01
            allowed[stem.index] = _unrecorded(stem)
        fields["stem"] = sf.spans
        for ri in q.remnant_indices:
            qex.append({"para": ri, "chars": [0, len(raw(ri))], "reason": "number_remnant"})
            allowed[ri] = set()
        items_opts = []
        for k, o in enumerate(opts):
            for x, y, why in o.excluded:
                if y > x:
                    qex.append({"para": o.index, "chars": [x, y], "reason": why})
            lf = _Field()
            lf.para(o.index, o.label_span[0], o.label_span[1], o.raw)
            tf = _Field()
            if d05:
                mo = method[1]["options"][k]
                tf.para(mo["para"], mo["chars"][0], mo["chars"][1], raw(mo["para"]), derived=True)
            else:
                tf.para(o.index, o.fs, o.fe, o.raw)
            fields[f"options[slot={k + 1}].label"] = lf.spans
            fields[f"options[slot={k + 1}].text"] = tf.spans
            items_opts.append({"slot": k + 1, "label": _LABELS[k], "text": tf.value()})
            allowed[o.index] = _unrecorded(o) if not (d05 and lo[k]) else _unrecorded(o, label_only=True)
        item = {"kind": "reading_question", "question_type": qtype, "stem": sf.value(), "options": items_opts}
        m = q.marker
        slot = list(q.option_indices).index(m["paragraph_index"]) + 1
        if d05 and method[1]["answer_slot"] != slot:
            raise DocxParserInternalError("method_a_result")
        checks = _checks_for(parsed, _touched(fields, qex), sdx)
        checks.append({"check_id": "DX10", "category": "answer_mapping", "result": "pass"})
        ref = _source_ref(parsed, g, gfp)
        ref["question_ordinal"] = q.question_ordinal
        ref["option_paragraph_indices"] = list(q.option_indices)
        questions.append({
            "item_key": make_docx_key("rq", source_id, g.group_ordinal, question=q.question_ordinal),
            "item": item, "answer_slot": slot,
            "provenance": {"status": "complete", "fields": fields, "excluded": qex},
            "source_ref": ref,
            "answer_source": {"kind": "docx_marker", "marker": m["kind"], "marker_paragraph_index": m["paragraph_index"],
                              "first_line_twips": m["first_line_twips"] if m["kind"] == "first_line_indent" else None},
            "checks": checks,
            "requires_human_review": d05 or any(c["result"] == "warn" for c in checks),
            "content_fingerprint": item_content_fingerprint(item),
            "option_text_fps": [text_fp(o["text"]) for o in items_opts]})
    ng = NormalizedGroup(g.group_ordinal, (a, b), g.directive_class, gfp, None, (), passage_rec, tuple(questions))
    _self_checks(parsed, g, ng, allowed)
    return ng


def _unrecorded(p: _Para, label_only: bool = False) -> set[int]:
    """Construction-rule allowed set: positions outside excluded tokens and outside the fragment."""
    cov = set()
    for x, y, _ in p.excluded:
        cov.update(range(x, y))
    if p.label_span:
        cov.update(range(*p.label_span))
    cov.update(range(p.fs, p.fe))
    return set(range(len(p.raw))) - cov


# ------------------------------------------------------------------------------------------ self checks

def _self_checks(parsed: ParsedDocument, g, ng: NormalizedGroup, allowed: dict[int, set[int]]) -> None:
    paras = {i: parsed.paragraphs[i].raw_text for i in range(parsed.paragraph_count)}
    a, b = g.paragraph_index_range
    recs = [("reading_passage", ng.passage)] + [("reading_question", q) for q in ng.questions]
    covered: dict[int, set[int]] = {}
    for rt, r in recs:                                                          # C-1, C-3
        pseudo = {"record_type": rt, "item": r["item"],
                  "ingest": {"source_kind": "docx", "provenance": r["provenance"]}}
        if provenance_problems(pseudo, paragraphs=paras):
            raise DocxParserInternalError("self_check_c1")
        for spans in r["provenance"]["fields"].values():
            for sp in spans:
                if sp["src"] == "para" and "derived" not in sp:
                    _cover(covered, sp["para"], sp["chars"])
        for x in r["provenance"]["excluded"]:
            _cover(covered, x["para"], x["chars"])
    for i in range(a, b):                                                       # C-2, C-8
        fl = parsed.paragraphs[i].flags
        if "empty" in fl or "in_table" in fl:
            continue
        if "\n" in paras[i]:
            raise DocxParserInternalError("self_check_c8")
        unrec = set(range(len(paras[i]))) - covered.get(i, set())
        if i not in allowed or unrec != allowed[i] or any(paras[i][k] not in WS_ASCII_R1 for k in unrec):
            raise DocxParserInternalError("self_check_c2")
    for _, r in recs:
        prov = r["provenance"]
        for path, spans in prov["fields"].items():                              # C-5
            for sp in spans:
                if sp.get("generated_by") == "blank_marker":
                    ev = sp["evidence"]["blank_line"]
                    match = [x for x in prov["excluded"] if x["reason"] == "underscore_token"
                             and x["para"] == ev["para"] and x["chars"] == ev["chars"]]
                    s, e = ev["chars"]
                    if not match or e - s < 4 or set(paras[ev["para"]][s:e]) != {"_"}:
                        raise DocxParserInternalError("self_check_c5")
        if "verified" in json.dumps(r, ensure_ascii=False):                     # C-6
            raise DocxParserInternalError("self_check_c6")
        item = r["item"]                                                        # C-7, C-8 (inner U+000D)
        texts = [x for x in item.get("text", "").split("\n")] if item["kind"] == "reading_passage" else \
            [item["stem"]] + [o["text"] for o in item["options"]]
        for t in texts:
            if t and (t[0] in WS_ALL or t[-1] in WS_ALL):
                raise DocxParserInternalError("self_check_c7")
            if "\r" in t:
                raise DocxParserInternalError("self_check_c8")
        for path, spans in prov["fields"].items():                              # C-9
            for sp in spans:
                if sp.get("src") == "para" and "derived" in sp:
                    if type(sp["para"]) is not int or sp["para"] not in g.passage_indices:
                        raise DocxParserInternalError("self_check_c9")


def _cover(covered: dict, para: int, chars) -> None:
    s = covered.setdefault(para, set())
    rng = set(range(chars[0], chars[1]))
    if s & rng:
        raise DocxParserInternalError("self_check_c3")
    s |= rng
