"""DOCX parser S2: document structure (parser specification rev. 5, §5 and §6).

`load_directive_config(path)` reads the externally supplied directive configuration
(`teps-docx-directive-config/2`) once and validates it fail-closed; `build_structure(parsed, config)` assigns a
role to every paragraph, finds the groups, classifies each directive, builds questions and options, locates the
answer markers and records group drafts and structure violations.

S2 does not change any text, does not call docnorm and writes nothing. The directive wording, the group start
pattern and the per-class stem setting live only in the configuration (PD-04, PU-07, S2-D1); this module holds no
data-derived phrase and no per-class behaviour. Messages carry codes and paragraph indices only: no document
text, no configuration fragment, no pattern, no path.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from pipeline.docx_package import DocxBlockError, DocxParserInternalError, PackageLimits, _read_input
from pipeline.docx_parser import ParsedDocument

__all__ = ["CONFIG_SCHEMA", "CONFIG_MAX_BYTES", "DRAFT_PRIORITY", "ROLES", "DirectiveConfig", "DocxConfigError",
           "StructuredDocument", "StructuredGroup", "StructuredQuestion", "build_structure", "config_from_bytes",
           "load_directive_config"]

CONFIG_SCHEMA = "teps-docx-directive-config/2"
CONFIG_MAX_BYTES = 64 * 1024            # initial safety limit (§6.3), not derived from data
MAX_PATTERN_CHARS = 512
ROLES = ("directive", "passage", "stem", "number_only", "option", "empty", "table")

_SCHEMA_FILE = Path(__file__).resolve().parents[1] / "schemas" / "staging_record.2.3.schema.json"
_ASCII_WS = " \t\n"
_OPTION = re.compile(r"\(([a-d])\)")                  # contracts/docnorm.py `_OPTION` (same definition)
_NUMBER_ONLY = re.compile(r"[0-9]{1,2}\.")
_Q_LABEL = re.compile(r"Q[.:]")
_SAFE_CODE = re.compile(r"[A-Za-z0-9_.:@-]{1,160}")
_DETAIL = re.compile(r"[a-z][a-z0-9_]*(?::[a-z0-9_.:@-]{1,40})?")   # spec §8.3
_CODE_WORD = re.compile(r"[a-z][a-z0-9_]*")
_TRACKED = ("tracked_deletion", "tracked_format_change")

# §5.6: (code, first word of detail) in priority order. The representative draft is the first reason found.
DRAFT_PRIORITY = (
    ("unsupported_structure", "table"),
    ("unsupported_structure", "line_break_in_paragraph"),
    ("unsupported_structure", "unmapped_symbol"),
    ("unsupported_structure", "tracked_deletion"),
    ("unsupported_structure", "tracked_format_change"),
    ("parse_failure", "unknown_directive"),
    ("parse_failure", "ambiguous_directive"),
    ("option_count", "count"),
    ("label_unresolved", "option_labels"),
    ("numbering_gap", "remnant"),
    ("passage_link", "no_passage"),
    ("passage_link", "interleaved_text"),
    ("parse_failure", "missing_stem_label"),
    ("parse_failure", "trailing_text"),
    ("answer_marker", "ambiguous_kind"),
    ("answer_marker", "multiple"),
    ("answer_marker", "missing"),
)
_RANK = {k: i for i, k in enumerate(DRAFT_PRIORITY)}
_S1_FLAG_DRAFTS = {"in_table": "table", "sym": "unmapped_symbol", "tracked_deletion": "tracked_deletion",
                   "tracked_format_change": "tracked_format_change"}


# ------------------------------------------------------------------------------------------------------ errors

class DocxConfigError(Exception):
    """The directive configuration is refused (spec §6.3). Message = `config_invalid:<sub>` only."""

    def __init__(self, sub: str):
        code = f"config_invalid:{sub}"
        self.code = code if _SAFE_CODE.fullmatch(code) else "config_invalid:unsafe_code"
        super().__init__(self.code)


def _schema_enums() -> tuple[tuple[str, ...], frozenset[str]]:
    """(directive_class enum, draftReason.code enum) from Staging Schema 2.3. Read-only."""
    try:
        schema = json.loads(_SCHEMA_FILE.read_text(encoding="utf-8"))
        classes = tuple(schema["$defs"]["docxSourceRef"]["properties"]["directive_class"]["enum"])
        codes = frozenset(schema["$defs"]["draftReason"]["properties"]["code"]["enum"])
    except Exception:
        raise DocxParserInternalError("schema_enum") from None
    if not classes or len(set(classes)) != len(classes) or not all(isinstance(c, str) for c in classes):
        raise DocxParserInternalError("schema_enum")
    return classes, codes


# ------------------------------------------------------------------------------------------------------ config

@dataclass(frozen=True, eq=False)
class DirectiveConfig:
    """A validated configuration. `repr` shows class names and the hash only (no pattern, no fragment)."""
    schema: str
    config_sha256: str
    group_start: re.Pattern = field(repr=False)
    classes: tuple[tuple[str, bool, tuple[str, ...]], ...] = field(repr=False)   # (class, stem, all_of), sorted

    def __repr__(self) -> str:
        return (f"DirectiveConfig(schema={self.schema!r}, config_sha256={self.config_sha256!r}, "
                f"classes={[c for c, _, _ in self.classes]!r})")


def _no_duplicates(pairs):
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise _DuplicateKey()
    return dict(pairs)


class _DuplicateKey(Exception):
    pass


def _reject_constant(_name):
    raise ValueError("constant")


def config_from_bytes(data: bytes) -> DirectiveConfig:
    """Validates configuration bytes (§6.3 steps 2-11). `load_directive_config` reads the file and calls this."""
    if not isinstance(data, (bytes, bytearray)):
        raise DocxConfigError("input:not_regular_file")
    data = bytes(data)
    if len(data) > CONFIG_MAX_BYTES:
        raise DocxConfigError("too_large")
    if data.startswith(b"\xef\xbb\xbf"):
        raise DocxConfigError("encoding")
    try:
        text = data.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        raise DocxConfigError("encoding") from None
    try:
        obj = json.loads(text, object_pairs_hook=_no_duplicates, parse_constant=_reject_constant)
    except _DuplicateKey:
        raise DocxConfigError("duplicate_key") from None
    except Exception:
        raise DocxConfigError("json") from None
    if not isinstance(obj, dict):
        raise DocxConfigError("json")
    if set(obj) != {"schema", "group_start", "classes"}:
        raise DocxConfigError("keys")
    if obj["schema"] != CONFIG_SCHEMA:
        raise DocxConfigError("schema")
    pattern = _pattern(obj["group_start"])
    classes = _classes(obj["classes"])
    return DirectiveConfig(schema=CONFIG_SCHEMA, config_sha256=hashlib.sha256(data).hexdigest(),
                           group_start=pattern, classes=classes)


def _pattern(gs) -> re.Pattern:
    if not isinstance(gs, dict) or set(gs) != {"pattern"}:
        raise DocxConfigError("pattern")
    p = gs["pattern"]
    if not isinstance(p, str) or not 1 <= len(p) <= MAX_PATTERN_CHARS:
        raise DocxConfigError("pattern")
    try:
        compiled = re.compile(p)
        empty_match = compiled.match("") is not None
    except Exception:
        raise DocxConfigError("pattern") from None
    if empty_match:
        raise DocxConfigError("pattern")
    return compiled


def _classes(items) -> tuple[tuple[str, bool, tuple[str, ...]], ...]:
    enum, _ = _schema_enums()
    if not isinstance(items, list) or len(items) != len(enum):
        raise DocxConfigError("classes")
    seen: dict[str, tuple[bool, tuple[str, ...]]] = {}
    for it in items:
        if not isinstance(it, dict) or set(it) != {"directive_class", "stem", "match"}:
            raise DocxConfigError("classes")
        name = it["directive_class"]
        if not isinstance(name, str) or name not in enum or name in seen:
            raise DocxConfigError("classes")
        if type(it["stem"]) is not bool:
            raise DocxConfigError("stem")
        m = it["match"]
        if not isinstance(m, dict) or set(m) != {"all_of"}:
            raise DocxConfigError("match")
        frags = m["all_of"]
        if (not isinstance(frags, list) or not frags or
                not all(isinstance(f, str) and f.strip() for f in frags) or len(set(frags)) != len(frags)):
            raise DocxConfigError("match")
        seen[name] = (it["stem"], tuple(frags))
    if set(seen) != set(enum):
        raise DocxConfigError("classes")
    sets = [frozenset(f) for _, f in seen.values()]
    if len(set(sets)) != len(sets):
        raise DocxConfigError("match")
    return tuple((n, seen[n][0], seen[n][1]) for n in sorted(seen))


def load_directive_config(path) -> DirectiveConfig:
    """Reads the configuration file once (S1 `_read_input`: no link, no reparse point, regular file, stable
    during the read, at most CONFIG_MAX_BYTES) and validates it. No location check (S2-D4: caller's job)."""
    try:
        data = _read_input(path, PackageLimits(max_input_bytes=CONFIG_MAX_BYTES))
    except DocxBlockError as e:
        detail = e.detail or ""
        if detail == "file_too_large" or e.code == "file_too_large" or detail.endswith("file_too_large"):
            raise DocxConfigError("too_large") from None
        if detail.startswith("input:"):
            raise DocxConfigError(detail) from None
        raise DocxConfigError("input:unreadable") from None
    except Exception:
        raise DocxConfigError("input:unreadable") from None
    return config_from_bytes(data)


# ------------------------------------------------------------------------------------------------------ result

@dataclass(frozen=True)
class StructuredQuestion:
    question_ordinal: int
    stem_index: int | None
    remnant_indices: tuple[int, ...]
    option_indices: tuple[int, ...]
    marker: dict | None                 # {"kind", "paragraph_index", "first_line_twips"}

    def to_dict(self) -> dict:
        return {"question_ordinal": self.question_ordinal, "stem_index": self.stem_index,
                "remnant_indices": list(self.remnant_indices), "option_indices": list(self.option_indices),
                "marker": None if self.marker is None else dict(self.marker)}


@dataclass(frozen=True)
class StructuredGroup:
    group_ordinal: int
    directive_index: int
    paragraph_index_range: tuple[int, int]
    directive_class: str | None
    passage_indices: tuple[int, ...]
    questions: tuple[StructuredQuestion, ...]
    draft: dict | None
    draft_reasons: tuple[dict, ...]

    def to_dict(self) -> dict:
        return {"group_ordinal": self.group_ordinal, "directive_index": self.directive_index,
                "paragraph_index_range": list(self.paragraph_index_range),
                "directive_class": self.directive_class, "passage_indices": list(self.passage_indices),
                "questions": [q.to_dict() for q in self.questions],
                "draft": None if self.draft is None else dict(self.draft),
                "draft_reasons": [dict(r) for r in self.draft_reasons]}


@dataclass(frozen=True)
class StructuredDocument:
    config_sha256: str
    paragraph_count: int
    roles: tuple[str, ...]
    groups: tuple[StructuredGroup, ...]
    structure_violations: tuple[dict, ...]   # {"rule", "detail", "paragraph_indices"}

    def to_dict(self) -> dict:
        return {"config_sha256": self.config_sha256, "paragraph_count": self.paragraph_count,
                "roles": list(self.roles), "groups": [g.to_dict() for g in self.groups],
                "structure_violations": [{"rule": v["rule"], "detail": v["detail"],
                                          "paragraph_indices": list(v["paragraph_indices"])}
                                         for v in self.structure_violations]}


# ------------------------------------------------------------------------------------------------------- build

@dataclass
class _P:
    """Per-paragraph facts (§5.2)."""
    index: int
    raw: str
    body: str
    lead: str
    table: bool
    empty: bool
    option: bool
    label: str | None
    tab: bool
    indent: bool
    first_line: int | None
    number: int | None
    q_label: bool
    flags: tuple[str, ...]


def _facts(parsed: ParsedDocument) -> list[_P]:
    out = []
    for i, p in enumerate(parsed.paragraphs):
        if p.index != i:
            raise DocxParserInternalError("paragraph_index")
        raw = p.raw_text
        body = raw.strip(_ASCII_WS)
        lead = raw[:len(raw) - len(raw.lstrip(_ASCII_WS))]
        flags = tuple(p.flags)
        table = "in_table" in flags
        empty = "empty" in flags
        if empty != (body == ""):
            raise DocxParserInternalError("empty_flag")
        m = _OPTION.match(body) if not (table or empty) else None
        fl = p.props.get("first_line_indent")
        if fl is not None and (type(fl) is not int or fl < 0):
            raise DocxParserInternalError("first_line_indent")
        num = None
        if not (table or empty) and _NUMBER_ONLY.fullmatch(body):
            num = int(body[:-1])
        out.append(_P(index=i, raw=raw, body=body, lead=lead, table=table, empty=empty, option=m is not None,
                      label=m.group(1) if m else None, tab="\t" in lead, indent=bool(fl), first_line=fl,
                      number=num, q_label=bool(_Q_LABEL.match(body)) and not (table or empty), flags=flags))
    return out


def _check_reason(code: str, detail: str, codes: frozenset[str]) -> None:
    if code not in codes or not _DETAIL.fullmatch(detail) or (code, detail.split(":")[0]) not in _RANK:
        raise DocxParserInternalError("draft_reason")


class _Group:
    def __init__(self, ordinal: int, start: int, end: int, codes: frozenset[str]):
        self.ordinal, self.start, self.end = ordinal, start, end
        self.codes = codes
        self.reasons: set[tuple[str, str]] = set()

    def draft(self, code: str, detail: str) -> None:
        _check_reason(code, detail, self.codes)
        self.reasons.add((code, detail))

    def sorted_reasons(self) -> tuple[dict, ...]:
        ordered = sorted(self.reasons, key=lambda r: (_RANK[(r[0], r[1].split(":")[0])], r[1]))
        return tuple({"code": c, "detail": d} for c, d in ordered)


def build_structure(parsed: ParsedDocument, config: DirectiveConfig) -> StructuredDocument:
    """§5. Raises `DocxBlockError("tracked_change_outside_group")` (§5.9) or `DocxParserInternalError`."""
    if not isinstance(config, DirectiveConfig) or not isinstance(parsed, ParsedDocument):
        raise DocxParserInternalError("bad_input")
    _, codes = _schema_enums()
    ps = _facts(parsed)
    n = len(ps)
    if n != parsed.paragraph_count or n < 1:
        raise DocxParserInternalError("paragraph_count")

    directives = [p.index for p in ps if not (p.table or p.empty) and config.group_start.match(p.raw)]
    first = directives[0] if directives else n

    # §5.9: tracked changes that cannot be attributed to a group → whole-document block.
    doc_flags = [f for f in parsed.findings if f.get("severity") == "draft_flag" and f.get("paragraph_index") is None]
    for f in doc_flags:
        if f.get("code") != "tracked_format_change":
            raise DocxParserInternalError("unexpected_document_flag")
    outside_tracked = [p.index for p in ps[:first] if any(t in p.flags for t in _TRACKED)]
    if outside_tracked or doc_flags:
        raise DocxBlockError("tracked_change_outside_group",
                             paragraph_index=outside_tracked[0] if outside_tracked else None)

    roles: list[str | None] = [None] * n
    violations: list[dict] = []

    # §5.3: paragraphs outside any group get their structural default role; V-02.
    for p in ps[:first]:
        roles[p.index] = _default_role(p)
    if not directives:
        violations.append({"rule": "V-02", "detail": "no_group_start", "paragraph_indices": ()})
    before = tuple(p.index for p in ps[:first] if not p.empty)
    if before:
        violations.append({"rule": "V-02", "detail": "text_before_first_directive", "paragraph_indices": before})

    groups = []
    bounds = directives + [n]
    for k, d in enumerate(directives):
        groups.append(_build_group(ps, roles, config, codes, k + 1, d, bounds[k + 1]))

    # §5.8 V-05: marker-like lead Tab / first-line indent outside option paragraphs (= docnorm anomalies).
    outside = tuple(p.index for p in ps if not (p.table or p.empty or p.option) and (p.tab or p.indent))
    if outside:
        violations.append({"rule": "V-05", "detail": "marker_outside_option", "paragraph_indices": outside})

    _self_check(parsed, ps, roles, groups, outside, n, directives)
    violations.sort(key=lambda v: (v["rule"], v["detail"]))
    for v in violations:
        if not _CODE_WORD.fullmatch(v["detail"]):
            raise DocxParserInternalError("violation_detail")
    return StructuredDocument(config_sha256=config.config_sha256, paragraph_count=n,
                              roles=tuple(roles), groups=tuple(groups),   # type: ignore[arg-type]
                              structure_violations=tuple(violations))


def _default_role(p: _P) -> str:
    if p.table:
        return "table"
    if p.empty:
        return "empty"
    if p.option:
        return "option"
    if p.number is not None:
        return "number_only"
    return "passage"


def _classify(directive: _P, config: DirectiveConfig) -> tuple[str | None, bool | None, str | None]:
    hits = [(c, stem) for c, stem, frags in config.classes if all(f in directive.raw for f in frags)]
    if len(hits) == 1:
        return hits[0][0], hits[0][1], None
    return None, None, "unknown_directive" if not hits else "ambiguous_directive"


def _build_group(ps: list[_P], roles: list, config: DirectiveConfig, codes: frozenset[str],
                 ordinal: int, start: int, end: int) -> StructuredGroup:
    g = _Group(ordinal, start, end, codes)
    roles[start] = "directive"
    cls, stem_mode, failure = _classify(ps[start], config)
    if failure:
        g.draft("parse_failure", failure)

    # S1 flags of every paragraph in the range (directive included) → group drafts (§5.5 table).
    for p in ps[start:end]:
        for f in p.flags:
            if f in _S1_FLAG_DRAFTS:
                g.draft("unsupported_structure", _S1_FLAG_DRAFTS[f])
            elif f.startswith("line_break:"):
                g.draft("unsupported_structure", f"line_break_in_paragraph:{f.split(':', 1)[1]}")

    # First pass roles and option blocks (S2-D5: empty paragraphs do not end a block).
    blocks: list[list[int]] = []
    segments: list[list[int]] = []      # non-empty paragraphs before each block
    current: list[int] | None = None
    pending: list[int] = []
    for p in ps[start + 1:end]:
        roles[p.index] = _default_role(p)
        if p.empty and not p.table:
            continue
        if p.option:
            if current is None:
                current = []
                blocks.append(current)
                segments.append(pending)
                pending = []
            current.append(p.index)
        else:
            current = None
            pending.append(p.index)
    trailing = pending if blocks else []

    passage: list[int] = []
    questions = []
    if not blocks:
        g.draft("option_count", "count:0")
        passage = [i for i in pending if roles[i] == "passage"]
    for q, (block, seg) in enumerate(zip(blocks, segments), start=1):
        questions.append(_question(ps, roles, g, q, block, seg, stem_mode, cls is not None, passage))
    if blocks and not passage:
        g.draft("passage_link", "no_passage")
    if trailing:
        g.draft("parse_failure", "trailing_text")

    reasons = g.sorted_reasons()
    return StructuredGroup(group_ordinal=ordinal, directive_index=start, paragraph_index_range=(start, end),
                           directive_class=cls, passage_indices=tuple(passage), questions=tuple(questions),
                           draft=dict(reasons[0]) if reasons else None, draft_reasons=reasons)


def _question(ps: list[_P], roles: list, g: _Group, q: int, block: list[int], seg: list[int],
              stem_mode: bool | None, classified: bool, passage: list[int]) -> StructuredQuestion:
    opts = [ps[i] for i in block]
    if len(opts) != 4:
        g.draft("option_count", f"count:{len(opts)}")
    elif "".join(o.label for o in opts) != "abcd":
        g.draft("label_unresolved", "option_labels")
    for o in opts:
        after = o.body[3:4]
        if after not in ("", " "):
            g.draft("label_unresolved", "option_labels")

    # Answer marker (S2-D7).
    marker = None
    both = [o for o in opts if o.tab and o.indent]
    marked = [o for o in opts if o.tab or o.indent]
    if both:
        g.draft("answer_marker", "ambiguous_kind")
    if not marked:
        g.draft("answer_marker", "missing")
    elif len(marked) > 1:
        g.draft("answer_marker", f"multiple:{len(marked)}")
    elif not both:
        m = marked[0]
        marker = {"kind": "tab" if m.tab else "first_line_indent", "paragraph_index": m.index,
                  "first_line_twips": None if m.tab else m.first_line}

    # Segment before the block: number remnants, stem, passage (§5.5).
    remnants = [i for i in seg if ps[i].number is not None]
    for i in remnants:
        if ps[i].number != q:
            g.draft("numbering_gap", f"remnant:{ps[i].number}")
    texts = [i for i in seg if roles[i] == "passage"]
    stem_index = None
    if classified and stem_mode:
        candidates = [i for i in seg if not ps[i].table]
        last = candidates[-1] if candidates else None
        if last is not None and roles[last] == "passage":
            stem_index = last
            roles[last] = "stem"
            texts.remove(last)
            if not ps[last].q_label:
                g.draft("parse_failure", "missing_stem_label")
        else:
            g.draft("parse_failure", "missing_stem_label")
    if q == 1:
        passage.extend(texts)
    elif texts and classified:
        g.draft("passage_link", "interleaved_text")
    return StructuredQuestion(question_ordinal=q, stem_index=stem_index, remnant_indices=tuple(remnants),
                              option_indices=tuple(block), marker=marker)


def _self_check(parsed: ParsedDocument, ps: list[_P], roles: list, groups: list[StructuredGroup],
                outside: tuple[int, ...], n: int, directives: list[int]) -> None:
    """§5.9 self checks; a failure means S2 (or its input) is inconsistent → internal error, nothing produced."""
    if len(roles) != n or any(r not in ROLES for r in roles):
        raise DocxParserInternalError("roles")
    expect = directives[0] if directives else n
    for g in groups:
        a, b = g.paragraph_index_range
        if a != expect or not a < b <= n or roles[a] != "directive":
            raise DocxParserInternalError("group_ranges")
        expect = b
    if expect != n:
        raise DocxParserInternalError("group_ranges")
    census = parsed.docnorm_census
    if len(outside) != census.get("anomalies"):
        raise DocxParserInternalError("anomaly_mismatch")
    markers = sum(1 for p in ps if p.option and not p.table and (p.tab or p.indent))
    if markers != census.get("markers"):
        raise DocxParserInternalError("marker_mismatch")
