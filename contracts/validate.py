"""Contract validation for content and glossary records.

Layer 1: JSON Schema (schemas/*.schema.json).
Layer 2: semantic rules that JSON Schema cannot express (cross-field equality,
         reference integrity inside one record, counting markers across fields).

`validate(record)` returns a list of human-readable error strings; empty = valid.
The pipeline, importer and admin service must call this before writing.

Staging records are validated by their `schema_version` (S4 spec rev5.2 §6.1):
- "2.1": frozen schema `staging_record.2.1.schema.json`, rules unchanged;
- "2.2": `staging_record.schema.json` (frozen; hash-pinned in tests); content items against their content
  schema, with `answer` not required when `ingest.answer_state = pending` (§6.3); drafts only against
  `draft_item.schema.json` (§6.4); approval contract rules of §6.7 (hashes from `contracts.hashes`).
- "2.3": `staging_record.2.3.schema.json` (docs/design/STAGING_SCHEMA_2_3_DESIGN.md): the 2.2 rules plus
  `ingest.source_kind`; DOCX records are additionally checked by `_docx_rules` (paragraph locations,
  provenance spans inside the record's paragraphs, the answer marker on the answer option).
A record is only ever validated against the schema of its own `schema_version`.
"""

from __future__ import annotations

import copy
import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterator, Mapping

from jsonschema import Draft202012Validator
from referencing import Registry, Resource

from contracts.hashes import answer_sha256, content_sha256

SCHEMA_DIR = Path(__file__).resolve().parents[1] / "schemas"
BLANK = "[[BLANK]]"
# Anything that looks like a marker but isn't exactly [[BLANK]] (or a [[a]]–[[d]] sentence label).
_MALFORMED_MARKER = re.compile(r"\[\[(?!BLANK\]\]|[a-d]\]\])[^\]]*\]\]|(?<!\[)(?i:\[\s*blank\s*\])(?!\])")

SCHEMA_BY_KIND = {
    "reading_passage": "reading_passage",
    "reading_question": "reading_question",
    "vocabulary_question": "vocabulary_question",
    "glossary_entry": "glossary_entry",
}


STAGING_SCHEMA_BY_VERSION = {"2.1": "staging_record.2.1", "2.2": "staging_record", "2.3": "staging_record.2.3"}
SUPPORTED_STAGING_VERSIONS = tuple(STAGING_SCHEMA_BY_VERSION)
CONTENT_RECORD_TYPES = ("reading_passage", "reading_question", "vocabulary_question")


@lru_cache(maxsize=1)
def _validators() -> dict[str, Draft202012Validator]:
    registry = Registry()
    for p in SCHEMA_DIR.glob("*.schema.json"):
        s = json.loads(p.read_text(encoding="utf-8"))
        r = Resource.from_contents(s)
        registry = registry.with_resource(s["$id"], r).with_resource(p.name, r)
    names = list(SCHEMA_BY_KIND.values()) + list(STAGING_SCHEMA_BY_VERSION.values())
    out = {
        n: Draft202012Validator(json.loads((SCHEMA_DIR / f"{n}.schema.json").read_text(encoding="utf-8")),
                                registry=registry)
        for n in names
    }
    # §6.3: with answer_state = pending, a question is validated against its content schema with
    # `answer` removed from `required`; every other rule of the content schema still applies.
    for kind in ("reading_question", "vocabulary_question"):
        s = copy.deepcopy(out[kind].schema)
        s["required"] = [f for f in s["required"] if f != "answer"]
        out[f"{kind}#pending"] = Draft202012Validator(s, registry=registry)
    return out


# ------------------------------------------------------------ helpers

def _strings(obj: Any) -> Iterator[str]:
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _strings(v)


def count_blanks(vocab_item: dict) -> int:
    """Total [[BLANK]] markers across every text field of a vocabulary item
    (context, options) — independent of context format."""
    fields = [vocab_item.get("context", {}), vocab_item.get("options", [])]
    return sum(s.count(BLANK) for f in fields for s in _strings(f))


def _option_ids(item: dict) -> set[str]:
    return {o.get("option_id") for o in item.get("options", [])}


# ------------------------------------------------------- semantic rules

def _answer_rules(item: dict) -> list[str]:
    errs: list[str] = []
    ids = _option_ids(item)
    ans = item.get("answer", {})
    if ans.get("option_id") is not None and ans["option_id"] not in ids:
        errs.append("answer.option_id does not belong to this question's options")

    judgements = []
    if "proposal" in ans:
        judgements.append(("answer.proposal", ans["proposal"]))
    a = ans.get("ai_assessment")
    if a:
        judgements += [("ai_assessment.proposer", a.get("proposer", {})),
                       ("ai_assessment.independent_check", a.get("independent_check", {}))]
    for name, j in judgements:
        oid = j.get("option_id")
        if oid is not None and oid not in ids:
            errs.append(f"{name}.option_id does not belong to this question's options")

    if a and a.get("proposer", {}).get("status") == "completed" \
            and a.get("independent_check", {}).get("status") == "completed":
        p, c = a["proposer"].get("option_id"), a["independent_check"].get("option_id")
        expected = "ambiguous" if p is None or c is None else ("agree" if p == c else "disagree")
        if a.get("agreement") != expected:
            errs.append(f"ai_assessment.agreement is '{a.get('agreement')}' but judgements imply '{expected}'")
    return errs


def _vocabulary_rules(item: dict) -> list[str]:
    errs: list[str] = []
    n = count_blanks(item)
    if n != 1:
        errs.append(f"vocabulary item must contain exactly one {BLANK} across all fields (found {n})")
    for s in _strings(item.get("context", {})):
        if _MALFORMED_MARKER.search(s):
            errs.append(f"malformed blank marker in context: {s!r}")
    return errs


def _term_appears(term: str, text: str) -> bool:
    """Loose inflection-tolerant check: each content word of the term must
    appear as a prefix match (e.g. 'call it a day' ↔ 'called it a day')."""
    words = [w for w in re.findall(r"[a-z']+", term.lower()) if len(w) >= 3] or term.lower().split()
    hay = text.lower()
    return all(re.search(r"\b" + re.escape(w[: max(3, len(w) - 2)]), hay) for w in words)


def _glossary_rules(entry: dict) -> list[str]:
    errs: list[str] = []
    sense_ids = [s["sense_id"] for s in entry.get("senses", [])]
    if len(sense_ids) != len(set(sense_ids)):
        errs.append("duplicate sense_id")
    linked = set(entry.get("linked_question_ids", []))
    ex_ids = [e["example_id"] for e in entry.get("examples", [])]
    if len(ex_ids) != len(set(ex_ids)):
        errs.append("duplicate example_id")
    for e in entry.get("examples", []):
        if "sense_id" in e and e["sense_id"] not in sense_ids:
            errs.append(f"example {e['example_id']} references a sense of another term")
        if e["source_type"] == "original" and e.get("source_question_id") not in linked:
            errs.append(f"original example {e['example_id']} cites a question not linked to this term")
        if e["source_type"] == "generated" and not _term_appears(entry["term"], e["text"]):
            errs.append(f"generated example {e['example_id']} does not contain the term")
    return errs


# ------------------------------------------------------- staging 2.2

def _approval_rules(record: dict, passages: Mapping[str, dict] | None) -> list[str]:
    """§6.7 contract rules. `review.status = approved` requires a matching `approvals.content`;
    `answer.status = verified` requires a matching `approvals.answer` (reading: hash incl. the linked
    passage text, so the passage must be supplied via `passages`). The reverse also holds here: an
    approval entry with status approved/verified requires the item to be in that status."""
    errs: list[str] = []
    item = record.get("item", {})
    appr = (record.get("ingest") or {}).get("approvals") or {}
    review = (item.get("review") or {}).get("status")
    c = appr.get("content")
    if review == "approved":
        if not c or c.get("status") != "approved":
            errs.append("approval: review.status is approved but approvals.content is missing or not approved")
        else:
            try:
                h = content_sha256(item)
            except ValueError as e:
                errs.append(f"approval: content hash not computable ({e})")
            else:
                if c.get("content_sha256") != h:
                    errs.append("approval: approvals.content.content_sha256 does not match the item content (stale approval)")
    elif c and c.get("status") == "approved":
        errs.append(f"approval: approvals.content is approved but review.status is {review!r}")

    if item.get("kind") not in ("reading_question", "vocabulary_question"):
        if "answer" in appr:
            errs.append("approval: approvals.answer is only allowed for questions")
        return errs
    a = appr.get("answer")
    status = (item.get("answer") or {}).get("status")
    if status == "verified":
        if not a or a.get("status") != "verified":
            errs.append("approval: answer.status is verified but approvals.answer is missing or not verified")
        else:
            passage = None
            if item.get("kind") == "reading_question":
                passage = (passages or {}).get(item.get("passage_id"))
                if passage is None:
                    errs.append("approval: verified reading answer cannot be checked without its linked passage "
                                "(pass passages={passage_id: passage_item})")
                    return errs
            try:
                h = answer_sha256(item, passage)
            except ValueError as e:
                errs.append(f"approval: answer hash not computable ({e})")
            else:
                if a.get("answer_sha256") != h:
                    errs.append("approval: approvals.answer.answer_sha256 does not match the item, options, answer "
                                "and (reading) passage text (stale approval)")
    elif a and a.get("status") == "verified":
        errs.append(f"approval: approvals.answer is verified but answer.status is {status!r}")
    return errs


def _validate_staging_22(record: dict, passages: Mapping[str, dict] | None,
                         schema: str = "staging_record") -> list[str]:
    """2.2 content-record validation; 2.3 uses the same path with its own schema (`schema`)."""
    errs = [f"schema: {'/'.join(map(str, e.absolute_path)) or '<root>'}: {e.message}"
            for e in _validators()[schema].iter_errors(record)]
    rt = record.get("record_type")
    if rt not in CONTENT_RECORD_TYPES:
        return errs                     # drafts (draft_item via $ref), withdrawals, retirements: schema only
    item = record.get("item")
    if not isinstance(item, dict):
        return errs
    kind = item.get("kind")
    if kind != rt:
        return errs + [f"item.kind {kind!r} does not match record_type {rt!r}"]
    has_answer = "answer" in item
    name = kind
    if kind != "reading_passage":
        state = (record.get("ingest") or {}).get("answer_state")
        if state == "present" and not has_answer:
            errs.append("answer_state is 'present' but the item has no answer")
        elif state == "pending" and has_answer:
            errs.append("answer_state is 'pending' but the item contains an answer")
        if not has_answer:
            name = f"{kind}#pending"
    errs += [f"item schema: {'/'.join(map(str, e.absolute_path)) or '<root>'}: {e.message}"
             for e in _validators()[name].iter_errors(item)]
    if kind in ("reading_question", "vocabulary_question") and has_answer:
        errs += _answer_rules(item)
    if kind == "vocabulary_question":
        errs += _vocabulary_rules(item)
    errs += _approval_rules(record, passages)
    return errs


# ------------------------------------------------------- staging 2.3 (DOCX cross-field rules)

_OPTION_TEXT_FIELD = re.compile(r"options\[slot=\d+\]\.text")


def _docx_rules(record: dict) -> list[str]:
    """Rules JSON Schema cannot express for `ingest.source_kind = docx` (design §6, §7, R-5):
    - content records need complete provenance (every character traceable to a paragraph);
    - `paragraph_index_range` is [start, end) with start < end <= paragraph_count;
    - `para` spans and excluded paragraphs lie inside the record's range; a `derived` span (option text
      reconstructed from a passage sentence) may point anywhere in the document, but only from option text;
    - questions carry `question_ordinal` and one distinct option paragraph per option, inside the range;
      passages carry neither;
    - `answer_source.marker_paragraph_index` is an option paragraph, and that option is `item.answer`."""
    ing = record.get("ingest")
    if not isinstance(ing, dict) or ing.get("source_kind") != "docx" or not isinstance(ing.get("source_ref"), dict):
        return []
    rt = record.get("record_type")
    item = record.get("item") if isinstance(record.get("item"), dict) else {}
    ref = ing["source_ref"]
    errs: list[str] = []
    n, rng = ref.get("paragraph_count"), ref.get("paragraph_index_range")
    ok_rng = isinstance(rng, list) and len(rng) == 2 and all(isinstance(x, int) for x in rng)
    if ok_rng and isinstance(n, int) and not rng[0] < rng[1] <= n:
        errs.append(f"source_ref.paragraph_index_range {rng} must satisfy start < end <= paragraph_count ({n})")

    def inside(p) -> bool:
        return ok_rng and isinstance(p, int) and rng[0] <= p < rng[1]

    def chars_ok(where: str, ch) -> None:
        if isinstance(ch, list) and len(ch) == 2 and all(isinstance(x, int) for x in ch) and ch[0] > ch[1]:
            errs.append(f"{where}: chars {ch} start after end")

    prov = ing.get("provenance") if isinstance(ing.get("provenance"), dict) else {}
    if rt in CONTENT_RECORD_TYPES and prov.get("status") != "complete":
        errs.append("docx content record: provenance status must be 'complete'")
    fields = prov.get("fields") if isinstance(prov.get("fields"), dict) else {}
    for path, spans in fields.items():
        for sp in spans if isinstance(spans, list) else []:
            if not isinstance(sp, dict) or sp.get("src") != "para":
                continue
            p = sp.get("para")
            chars_ok(f"provenance {path}", sp.get("chars"))
            if "derived" in sp:
                if not _OPTION_TEXT_FIELD.fullmatch(path):
                    errs.append(f"provenance {path}: 'derived' spans are allowed only in option text")
                if isinstance(p, int) and isinstance(n, int) and not p < n:
                    errs.append(f"provenance {path}: paragraph {p} is outside the document ({n} paragraphs)")
            elif isinstance(p, int) and not inside(p):
                errs.append(f"provenance {path}: paragraph {p} outside source_ref.paragraph_index_range {rng}")
    for x in prov.get("excluded") if isinstance(prov.get("excluded"), list) else []:
        if isinstance(x, dict) and isinstance(x.get("para"), int):
            chars_ok("provenance excluded", x.get("chars"))
            if not inside(x["para"]):
                errs.append(f"provenance excluded: paragraph {x['para']} outside "
                            f"source_ref.paragraph_index_range {rng}")

    is_q = rt in ("reading_question", "vocabulary_question")
    qo, opi = ref.get("question_ordinal"), ref.get("option_paragraph_indices")
    opts = item.get("options") if isinstance(item.get("options"), list) else []
    if is_q:
        if qo is None:
            errs.append("docx question: source_ref.question_ordinal is required")
        if opi is None:
            errs.append("docx question: source_ref.option_paragraph_indices is required")
        elif isinstance(opi, list):
            if len(opi) != len(opts):
                errs.append(f"docx question: {len(opi)} option paragraphs for {len(opts)} options")
            if len(set(opi)) != len(opi):
                errs.append("docx question: option paragraphs must be distinct")
            for p in opi:
                if isinstance(p, int) and not inside(p):
                    errs.append(f"docx question: option paragraph {p} outside source_ref.paragraph_index_range {rng}")
    elif rt == "reading_passage" and (qo is not None or opi is not None):
        errs.append("docx passage: question_ordinal / option_paragraph_indices belong to questions")
    asrc = ing.get("answer_source")
    if is_q and isinstance(asrc, dict) and isinstance(opi, list):
        mpi = asrc.get("marker_paragraph_index")
        if mpi not in opi:
            errs.append(f"answer_source: marker paragraph {mpi} is not one of the option paragraphs {opi}")
        else:
            k = opi.index(mpi)
            ans = item.get("answer") if isinstance(item.get("answer"), dict) else {}
            if k < len(opts) and isinstance(opts[k], dict) and opts[k].get("option_id") != ans.get("option_id"):
                errs.append("answer_source: the marked option is not item.answer.option_id")
    return errs


# ----------------------------------------------------------------- API

def validate(record: dict, *, passages: Mapping[str, dict] | None = None) -> list[str]:
    """`passages` (staging 2.2 and 2.3): {passage_id: reading passage item}, needed to check the answer
    approval of a verified reading question (its hash includes the passage text, §6.6)."""
    if "record_type" in record:
        version = record.get("schema_version")
        if version == "2.2":
            return _validate_staging_22(record, passages)
        if version == "2.3":
            return _validate_staging_22(record, passages, STAGING_SCHEMA_BY_VERSION["2.3"]) + _docx_rules(record)
        if version != "2.1":
            return [f"unsupported staging schema_version: {version!r} (expected '2.1', '2.2' or '2.3')"]
        schema = STAGING_SCHEMA_BY_VERSION["2.1"]
        item = record.get("item", {})
    else:
        schema = SCHEMA_BY_KIND.get(record.get("kind", ""))
        item = record
        if schema is None:
            return [f"unknown record kind: {record.get('kind')!r}"]

    errs = [f"schema: {'/'.join(map(str, e.absolute_path)) or '<root>'}: {e.message}"
            for e in _validators()[schema].iter_errors(record)]

    kind = item.get("kind")
    if kind in ("reading_question", "vocabulary_question"):
        errs += _answer_rules(item)
    if kind == "vocabulary_question":
        errs += _vocabulary_rules(item)
    if kind == "glossary_entry":
        errs += _glossary_rules(item)
    return errs
