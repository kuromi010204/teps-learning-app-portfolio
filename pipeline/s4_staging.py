"""S4 staging records 2.2 and 2.3: migration, provenance checks, approval binding and the workspace that
writes the ID registry and the decision log under the pipeline lock (spec rev5.2 §4.4, §6, §13; Schema 2.3:
docs/design/STAGING_SCHEMA_2_3_DESIGN.md).

Pure functions (no I/O):
  migrate_2_1_to_2_2(record)          §6.9, idempotent
  read_as_2_3(record, passage)        read-time view of a legacy 2.1/2.2 record as 2.3 (source_kind pdf_ocr);
                                      never mutates the input, never changes a hash; no bulk migration
  provenance_problems(record, ...)    §6.5 checks 1-5
  approval_state(record, passage)     which approvals are stale (§6.7)
  invalidate_stale(record, passage)   §6.7: content -> needs_review, answer -> review_required (+ log lines)
  carry_over(record, decisions, ...)  §6.8 re-run carry-over of approvals
  approve_content / reject_content / verify_answer / reject_answer
                                      record a user decision and bind it to the current hash
Workspace (I/O, under data_dir/locks/pipeline.lock):
  S4Workspace(data_dir, source_id)    registry + decision log; every change and its log line are written
                                      under one lock, registry atomically, log append-only.

S4 never sets `review.status = approved` or `answer.status = verified`; only the user-decision functions
above do, with actor `user:<id>`. A change of answer approval never changes content approval (§13.3).
"""

from __future__ import annotations

import copy
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Mapping

from contracts.hashes import answer_sha256, content_sha256
from contracts.validate import validate
from contracts.attestation import AttestationError
from pipeline.fingerprints import _pipeline_lock, _write_atomic
from pipeline.s4_attestations import append_attestation, attestation_path
from pipeline.s4_decisions import append as log_append
from pipeline.s4_decisions import log_path, make_entry, read_log
from pipeline.s4_registry import (Candidate, Registry, RegistryError, Resolution, parse_item_key, random_id,
                                  registry_path, validate_source_id)

__all__ = [
    "COMPAT_CONVERTER", "S4Workspace", "STAGING_VERSIONS", "StagingError", "approval_state", "approve_content",
    "carry_over", "field_value", "final_fields", "invalidate_stale", "migrate_2_1_to_2_2", "provenance_problems",
    "read_as_2_3", "reject_answer", "reject_content", "verify_answer",
]

STAGING_VERSIONS = ("2.2", "2.3")            # versions the approval and carry-over functions accept
COMPAT_CONVERTER = "s4-compat-2.3/1"          # recorded in ingest.converted_from by read_as_2_3
QUESTION_TYPES = ("reading_question", "vocabulary_question")
CONTENT_TYPES = ("reading_passage",) + QUESTION_TYPES
_ID_FIELD = {"reading_passage": "passage_id", "reading_question": "question_id", "vocabulary_question": "question_id"}
USER_ACTOR = re.compile(r"^user:[A-Za-z0-9_.-]+$")


class StagingError(ValueError):
    """A staging operation was refused (invalid record, wrong state, wrong actor, ...)."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ------------------------------------------------------------------ §6.9 migration

def migrate_2_1_to_2_2(record: dict) -> dict:
    """Pure and idempotent. 2.1 -> 2.2 adds only the §6.9 fields and changes nothing else; a 2.2 record
    is returned unchanged (as a copy). Any other version is refused."""
    version = record.get("schema_version")
    if version == "2.2":
        return copy.deepcopy(record)
    if version != "2.1":
        raise StagingError(f"cannot migrate schema_version {version!r}")
    rt = record.get("record_type")
    if rt not in CONTENT_TYPES:
        raise StagingError(f"2.1 has no record_type {rt!r}")
    out = copy.deepcopy(record)
    item = out["item"]
    ing = out["ingest"]
    for f in ("item_key", "words_ref", "approvals", "provenance", "critical_tokens", "corrections",
              "language_segments", "answer_state"):
        if f in ing:
            raise StagingError(f"2.1 record already carries the 2.2 field ingest.{f}")
    out["schema_version"] = "2.2"
    ing["item_key"] = f"legacy:{item[_ID_FIELD[rt]]}"
    ing["words_ref"] = []
    ing["approvals"] = {}
    ing["provenance"] = {"status": "not_available"}
    ing["critical_tokens"] = []
    ing["corrections"] = []
    ing["language_segments"] = []
    if rt in QUESTION_TYPES:
        ing["answer_state"] = "present" if "answer" in item else "pending"
    return out


def read_as_2_3(record: dict, passage: dict | None = None) -> dict:
    """Read-time compatibility view of a legacy record as Schema 2.3 (design R-1.2, decision S-06).

    - 2.3 input: validated and returned as a copy.
    - 2.2 / 2.1 content or draft records: validated against their own version first; 2.1 goes through
      `migrate_2_1_to_2_2`; then `schema_version = "2.3"`, `ingest.source_kind = "pdf_ocr"` (a 2.1/2.2 record
      is OCR by definition: no other source existed) and `ingest.converted_from = {schema_version,
      converter: COMPAT_CONVERTER}`. Nothing else changes, so content and answer hashes and every approval stay
      valid; the result is validated as 2.3.
    - withdrawal / retirement records carry no source data and are not converted (validate them in their own
      version).
    The input is never mutated and nothing is written: stored 2.2 files stay 2.2 (no bulk migration).
    `passage`: the linked passage item, needed when a reading question's verified answer is checked."""
    version, rt = record.get("schema_version"), record.get("record_type")
    passages = {passage["passage_id"]: passage} if passage else None
    if version not in ("2.1", "2.2", "2.3"):
        raise StagingError(f"cannot read schema_version {version!r} as 2.3")
    if rt not in CONTENT_TYPES + ("draft",):
        raise StagingError(f"record_type {rt!r} has no source data; validate it in its own version")
    errs = validate(record, passages=passages)
    if errs:
        raise StagingError(f"{version} record is not valid: " + "; ".join(errs))
    if version == "2.3":
        return copy.deepcopy(record)
    out = migrate_2_1_to_2_2(record) if version == "2.1" else copy.deepcopy(record)
    ing = out["ingest"]
    out["schema_version"] = "2.3"
    out["ingest"] = {"source_kind": "pdf_ocr", **ing,
                     "converted_from": {"schema_version": version, "converter": COMPAT_CONVERTER}}
    if rt in CONTENT_TYPES and content_sha256(out["item"]) != content_sha256(record["item"]):
        raise StagingError("compatibility conversion changed the content hash")    # defensive; item untouched
    errs = validate(out, passages=passages)
    if errs:
        raise StagingError("converted record is not a valid 2.3 record: " + "; ".join(errs))
    return out


# ------------------------------------------------------------------ fields and §6.5 provenance

_PATH = re.compile(r"([A-Za-z_]+)(?:\[(?:slot=(\d+)|(\d+))\])?")


def field_value(item: dict, path: str):
    """Resolve a provenance field path: `stem`, `title`, `text`, `context.text`, `context.turns[0].text`,
    `context.turns[1].speaker`, `options[slot=3].text`, `options[slot=3].label` (slots are 1-based)."""
    cur = item
    for part in path.split("."):
        m = _PATH.fullmatch(part)
        if not m or not isinstance(cur, dict) or m.group(1) not in cur:
            raise KeyError(path)
        cur = cur[m.group(1)]
        if m.group(2) is not None:                      # [slot=n]
            if not isinstance(cur, list) or not 1 <= int(m.group(2)) <= len(cur):
                raise KeyError(path)
            cur = cur[int(m.group(2)) - 1]
        elif m.group(3) is not None:                    # [n]
            if not isinstance(cur, list) or not 0 <= int(m.group(3)) < len(cur):
                raise KeyError(path)
            cur = cur[int(m.group(3))]
    if not isinstance(cur, str):
        raise KeyError(path)
    return cur


def final_fields(item: dict) -> list[str]:
    """Every text field of a content item that provenance must cover when status = complete."""
    kind = item.get("kind")
    out: list[str] = []
    if kind == "reading_passage":
        out = ["text"] + (["title"] if isinstance(item.get("title"), str) else [])
    elif kind == "reading_question":
        out = ["stem"] if item.get("stem") else []
    elif kind == "vocabulary_question":
        ctx = item.get("context", {})
        if ctx.get("format") == "sentence":
            out = ["context.text"]
        else:
            for i, _ in enumerate(ctx.get("turns", [])):
                out += [f"context.turns[{i}].speaker", f"context.turns[{i}].text"]
    for s, _ in enumerate(item.get("options", []), start=1):
        out += [f"options[slot={s}].label", f"options[slot={s}].text"]
    return out


_GENERATED = {"word_space": lambda t: t == " ", "line_join": lambda t: t == " ",
              "paragraph_break": lambda t: t == "\n\n", "blank_marker": lambda t: t == "[[BLANK]]",
              "sentence_label": lambda t: re.fullmatch(r"\[\[[a-d]\]\]", t) is not None}

# Paragraph separator in passage text, by source kind (decision D-R2, 2026-11-19): DOCX passages join their
# paragraphs with one U+000A (architecture D-03 / mapping U-03); OCR text keeps the 2.2 rule "\n\n", so OCR
# records, their hashes and approvals are unchanged. A record without `source_kind` (2.1 / 2.2) is OCR.
PARAGRAPH_SEPARATOR = {"pdf_ocr": "\n\n", "docx": "\n"}


def _generated_ok(kind: str, text: str, source_kind: str | None) -> bool:
    if kind == "paragraph_break":
        return text == PARAGRAPH_SEPARATOR["docx" if source_kind == "docx" else "pdf_ocr"]
    return _GENERATED[kind](text)


def _alnum(s: str) -> str:
    return "".join(ch for ch in s if ch.isalnum())


def provenance_problems(record: dict, words: Mapping[str, str] | None = None,
                        region_words: Iterable[str] | None = None, *,
                        paragraphs: Mapping[int, str] | None = None) -> list[str]:
    """§6.5 checks. `words`: {word_id: text} from the record's word file(s); `region_words`: ids of every
    word inside the item region (for check 5). Without `words`, only structural checks run.
    Schema 2.3 DOCX: `paragraphs`: {paragraph index: paragraph text} checks that every `para` span is an
    unchanged copy of `paragraphs[para][chars]` (structural checks only without it).
    Status `not_available` has nothing to check; `partial` checks the listed fields only;
    `complete` additionally requires every final field (check 1 on all of them) and check 5."""
    ing = record.get("ingest", {})
    prov = ing.get("provenance", {})
    status = prov.get("status")
    if status == "not_available":
        return []
    item = record.get("item", {})
    errs: list[str] = []
    fields = prov.get("fields", {})
    if status == "complete":
        missing = [f for f in final_fields(item) if f not in fields]
        if missing:
            errs.append(f"provenance complete but fields not covered: {missing}")
    corrections = {c["id"]: c for c in ing.get("corrections", [])}
    n_refs = len(ing.get("words_ref", []))
    used: set[str] = set()
    for path, spans in fields.items():
        try:
            value = field_value(item, path)
        except KeyError:
            errs.append(f"provenance field {path!r} does not exist in the item")
            continue
        pos = 0
        for sp in sorted(spans, key=lambda s: s["span"][0]):
            s, e = sp["span"]
            if s != pos:
                errs.append(f"{path}: characters [{pos}, {s}) not covered exactly once" if s > pos
                            else f"{path}: spans overlap at {s}")
            if e <= s or e > len(value):
                errs.append(f"{path}: span [{s}, {e}) outside the field (length {len(value)})")
            pos = max(pos, e)
            text = value[s:e]
            src = sp["src"]
            if src == "word":
                used.add(sp["word"])
                if sp["words_file"] >= n_refs:
                    errs.append(f"{path}: span [{s}, {e}) refers to words_file {sp['words_file']} "
                                f"but words_ref has {n_refs}")
                if words is not None:
                    w = words.get(sp["word"])
                    a, b = sp["chars"]
                    if w is None:
                        errs.append(f"{path}: unknown word {sp['word']}")
                    elif w[a:b] != text or b - a != e - s:
                        errs.append(f"{path}: span [{s}, {e}) is not an unchanged copy of {sp['word']}[{a}:{b}]")
            elif src == "generated":
                if not _generated_ok(sp["generated_by"], text, ing.get("source_kind")):
                    errs.append(f"{path}: generated {sp['generated_by']} produced {text!r}")
                if sp["generated_by"] == "blank_marker" and "blank_line" not in (sp.get("evidence") or {}):
                    errs.append(f"{path}: blank_marker without evidence.blank_line")
            elif src == "combined":
                used.update(sp["words"])
                if words is not None:
                    toks = [words.get(w) for w in sp["words"]]
                    if None in toks:
                        errs.append(f"{path}: combined span uses an unknown word")
                    elif text == "[[BLANK]]":
                        if not any(set(t) == {"_"} for t in toks if t):
                            errs.append(f"{path}: combined blank needs an underscore token")
                    elif _alnum(text) != _alnum("".join(toks)):
                        errs.append(f"{path}: combined span changes content characters "
                                    f"({text!r} from {toks!r})")
            elif src == "para":
                if "\n" in text:                                    # U+000A is the DOCX paragraph separator (D-R2)
                    errs.append(f"{path}: span [{s}, {e}) copies a line break; U+000A is reserved as the "
                                "paragraph separator (a line break inside a paragraph is a draft case)")
                if paragraphs is not None:
                    ptext = paragraphs.get(sp["para"])
                    a, b = sp["chars"]
                    if ptext is None:
                        errs.append(f"{path}: unknown paragraph {sp['para']}")
                    elif ptext[a:b] != text or b - a != e - s:
                        errs.append(f"{path}: span [{s}, {e}) is not an unchanged copy of paragraph "
                                    f"{sp['para']}[{a}:{b}]")
            elif src == "correction":
                used.update(sp["words"])
                c = corrections.get(sp["correction"])
                if c is None or c["status"] != "accepted":
                    errs.append(f"{path}: span [{s}, {e}) uses correction {sp['correction']} which is not accepted")
                elif c["field"] != path:
                    errs.append(f"{path}: correction {c['id']} belongs to field {c['field']!r}")
                elif c["proposed"] != text:
                    errs.append(f"{path}: corrected text {text!r} differs from the accepted proposal {c['proposed']!r}")
        if pos != len(value):
            errs.append(f"{path}: characters [{pos}, {len(value)}) not covered")
    if status == "complete" and region_words is not None:
        excluded = set()
        for x in prov.get("excluded", []):
            excluded.update([x["word"]] if "word" in x else x["words"])
        missing = sorted(set(region_words) - used - excluded)
        if missing:
            errs.append(f"region words neither in a span nor excluded: {missing}")
    return errs


# ------------------------------------------------------------------ §6.6/6.7 approvals

def _hashes(record: dict, passage: dict | None) -> tuple[str, str | None]:
    item = record["item"]
    ch = content_sha256(item)
    ah = None
    if item["kind"] in QUESTION_TYPES and "answer" in item:
        if item["kind"] == "reading_question" and passage is None:
            raise StagingError("a reading question's answer hash needs its passage")
        ah = answer_sha256(item, passage)
    return ch, ah


def approval_state(record: dict, passage: dict | None = None) -> dict:
    """{"content": ok|stale|none, "answer": ok|stale|none} for the record's approvals."""
    ch, ah = _hashes(record, passage)
    appr = record["ingest"].get("approvals", {})
    out = {}
    c = appr.get("content")
    out["content"] = "none" if c is None else ("ok" if c["content_sha256"] == ch else "stale")
    a = appr.get("answer")
    out["answer"] = "none" if a is None else ("ok" if ah is not None and a["answer_sha256"] == ah else "stale")
    return out


def _record_kind(record: dict) -> str:
    return "passage" if record["record_type"] == "reading_passage" else "question"


def invalidate_stale(record: dict, passage: dict | None = None, *, run_id: str | None = None,
                     at: str | None = None) -> tuple[dict, list[dict]]:
    """§6.7: on a hash mismatch content -> needs_review (approvals.content removed) and/or
    answer -> review_required with verification removed (approvals.answer removed); one
    `approval_invalidated` line per invalidated approval, with old and new hash. Content and answer are
    handled independently (§13.3). Returns (new record, log entries)."""
    at = at or _now()
    rec = copy.deepcopy(record)
    item, ing = rec["item"], rec["ingest"]
    state = approval_state(rec, passage)
    ch, ah = _hashes(rec, passage)
    entries = []
    if state["content"] == "stale":
        old = ing["approvals"].pop("content")
        if item.get("review", {}).get("status") in ("approved", "rejected"):
            item["review"] = {"status": "needs_review"}
        entries.append(make_entry(decision="approval_invalidated", actor="s4", at=at, run_id=run_id,
                                  item_key=ing["item_key"], record=_record_kind(rec), content_sha256=ch,
                                  target={"scope": "content", "old_content_sha256": old["content_sha256"],
                                          "new_content_sha256": ch, "invalidated_decision": old["decision"]}))
    if state["answer"] == "stale":
        old = ing["approvals"].pop("answer")
        ans = item.get("answer")
        if ans and ans.get("status") in ("verified", "rejected"):
            ans["status"] = "review_required"
            ans.pop("verification", None)
        entries.append(make_entry(decision="approval_invalidated", actor="s4", at=at, run_id=run_id,
                                  item_key=ing["item_key"], record=_record_kind(rec), answer_sha256=ah,
                                  target={"scope": "answer", "old_answer_sha256": old["answer_sha256"],
                                          "new_answer_sha256": ah, "invalidated_decision": old["decision"]}))
    return rec, entries


def _require_user(actor: str) -> None:
    if not isinstance(actor, str) or not USER_ACTOR.match(actor):
        raise StagingError(f"approvals are user decisions; actor {actor!r} is not 'user:<id>'")


def _require_valid(record: dict, passage: dict | None) -> None:
    passages = {passage["passage_id"]: passage} if passage else None
    errs = validate(record, passages=passages)
    if errs:
        raise StagingError("record is not valid: " + "; ".join(errs))


def _content_decision(record, status, decision, actor, at, run_id, note, passage=None):
    _require_user(actor)
    if record.get("schema_version") not in STAGING_VERSIONS or record.get("record_type") not in CONTENT_TYPES:
        raise StagingError("content decisions apply to 2.2 and 2.3 content records only")
    at = at or _now()
    rec = copy.deepcopy(record)
    ch = content_sha256(rec["item"])
    e = make_entry(decision=decision, actor=actor, at=at, run_id=run_id, item_key=rec["ingest"]["item_key"],
                   record=_record_kind(rec), content_sha256=ch, note=note)
    rec["item"]["review"] = {"status": status, "reviewed_at": at}
    rec["ingest"]["approvals"]["content"] = {"status": status, "content_sha256": ch, "at": at, "by": "user",
                                             "decision": e["id"]}
    _require_valid(rec, passage)
    return rec, e


def approve_content(record: dict, passage: dict | None = None, *, actor: str, at: str | None = None,
                   run_id: str | None = None, note: str | None = None) -> tuple[dict, dict]:
    """User approval of the transcription, bound to the current content_sha256. Answer untouched.
    `passage` is needed only to re-check a reading question whose answer is already verified."""
    return _content_decision(record, "approved", "content_approved", actor, at, run_id, note, passage)


def reject_content(record: dict, passage: dict | None = None, *, actor: str, at: str | None = None,
                   run_id: str | None = None, note: str | None = None) -> tuple[dict, dict]:
    return _content_decision(record, "rejected", "content_rejected", actor, at, run_id, note, passage)


def _answer_decision(record, passage, status, decision, actor, at, run_id, note):
    _require_user(actor)
    if record.get("schema_version") not in STAGING_VERSIONS or record.get("record_type") not in QUESTION_TYPES:
        raise StagingError("answer decisions apply to 2.2 and 2.3 question records only")
    if record["ingest"].get("answer_state") != "present" or "answer" not in record["item"]:
        raise StagingError("answer_state is pending: there is no answer to decide (S8 writes it first, §6.3)")
    ans = record["item"]["answer"]
    if status == "verified":
        if ans.get("status") != "review_required" or ans.get("option_id") is None:
            raise StagingError(f"only a review_required answer with an option can be verified "
                               f"(status {ans.get('status')!r})")
    at = at or _now()
    rec = copy.deepcopy(record)
    ans = rec["item"]["answer"]
    ans["status"] = status
    if status == "verified":
        method = "answer_key_confirmed" if ans.get("origin") == "answer_key" else "user_approved"
        ans["verification"] = {"method": method, "verified_by": "user", "verified_at": at}
    else:
        ans.pop("verification", None)
    ah = answer_sha256(rec["item"], passage)
    e = make_entry(decision=decision, actor=actor, at=at, run_id=run_id, item_key=rec["ingest"]["item_key"],
                   record="question", answer_sha256=ah, note=note)
    rec["ingest"]["approvals"]["answer"] = {"status": status, "answer_sha256": ah, "at": at, "by": "user",
                                            "decision": e["id"]}
    _require_valid(rec, passage)
    return rec, e


def verify_answer(record: dict, passage: dict | None = None, *, actor: str, at: str | None = None,
                  run_id: str | None = None, note: str | None = None) -> tuple[dict, dict]:
    """User verification of an existing answer, bound to answer_sha256 (reading: incl. passage text).
    Content review untouched (§13.3). Writing or choosing the answer itself is S8 (ST-10b/c)."""
    return _answer_decision(record, passage, "verified", "answer_verified", actor, at, run_id, note)


def reject_answer(record: dict, passage: dict | None = None, *, actor: str, at: str | None = None,
                  run_id: str | None = None, note: str | None = None) -> tuple[dict, dict]:
    return _answer_decision(record, passage, "rejected", "answer_rejected", actor, at, run_id, note)


def carry_over(record: dict, decisions: list[dict], passage: dict | None = None, *, run_id: str | None = None,
               at: str | None = None) -> tuple[dict, list[dict]]:
    """§6.8 re-run: rebuild approvals from the latest content (answer) decision for the record's item_key
    whose hash equals the new projection. If the latest such decision has a different hash, the approval
    is not carried and one `approval_invalidated` line is returned. Input approvals are ignored.

    Safety (Schema 2.3 review R-7.11): only 2.2 / 2.3 content records are accepted, and the record must be
    valid in its own version *before* any approval is restored (validated with approvals removed and
    statuses reset, i.e. the state carry-over starts from). The result, with the restored approvals, is
    validated again, which re-checks every restored hash. A refused record yields no decision lines."""
    _require_carry_over_input(record, passage)
    at = at or _now()
    rec = copy.deepcopy(record)
    item, ing = rec["item"], rec["ingest"]
    key = ing["item_key"]
    ing["approvals"] = {}
    ch, ah = _hashes(rec, passage)
    mine = [d for d in decisions if d["item_key"] == key]
    entries = []

    def latest(kinds, hfield, h):
        hits = [d for d in mine if d["decision"] in kinds and d[hfield] == h]
        last_any = next((d for d in reversed(mine) if d["decision"] in kinds), None)
        return (hits[-1] if hits else None), last_any

    def already_invalidated(scope, kinds, decision_id, new_hash):
        # D-21 (rule R1): skip the invalidation line if the most recent invalidation of this scope, in log
        # order, already records the same approval decision and the same new hash, and no approval or
        # rejection of this scope came after it. A further change (other hash) or a new decision is logged.
        # Accepted limitation D-21a: a carried-over restoration is not logged, so h1 -> h2 -> h1 -> h2
        # records the h2 invalidation once; the returned record's state is still correct.
        for d in reversed(mine):
            if d["decision"] in kinds:
                return False
            if d["decision"] == "approval_invalidated" and d["target"]["scope"] == scope:
                return (d["target"]["invalidated_decision"] == decision_id
                        and d["target"][f"new_{scope}_sha256"] == new_hash)
        return False

    hit, last = latest(("content_approved", "content_rejected"), "content_sha256", ch)
    if hit:
        status = "approved" if hit["decision"] == "content_approved" else "rejected"
        ing["approvals"]["content"] = {"status": status, "content_sha256": ch, "at": hit["at"], "by": "user",
                                       "decision": hit["id"]}
        item["review"] = {"status": status, "reviewed_at": hit["at"]}
    else:
        if item.get("review", {}).get("status") in ("approved", "rejected"):
            item["review"] = {"status": "needs_review"}
        if last and not already_invalidated("content", ("content_approved", "content_rejected"), last["id"], ch):
            entries.append(make_entry(decision="approval_invalidated", actor="s4", at=at, run_id=run_id,
                                      item_key=key, record=_record_kind(rec), content_sha256=ch,
                                      target={"scope": "content", "old_content_sha256": last["content_sha256"],
                                              "new_content_sha256": ch, "invalidated_decision": last["id"]}))
    if item["kind"] in QUESTION_TYPES and ah is not None:
        hit, last = latest(("answer_verified", "answer_rejected"), "answer_sha256", ah)
        ans = item["answer"]
        if hit:
            status = "verified" if hit["decision"] == "answer_verified" else "rejected"
            ing["approvals"]["answer"] = {"status": status, "answer_sha256": ah, "at": hit["at"], "by": "user",
                                          "decision": hit["id"]}
            ans["status"] = status
            if status == "verified":
                method = "answer_key_confirmed" if ans.get("origin") == "answer_key" else "user_approved"
                ans["verification"] = {"method": method, "verified_by": "user", "verified_at": hit["at"]}
            else:
                ans.pop("verification", None)
        else:
            if ans.get("status") in ("verified", "rejected"):
                ans["status"] = "review_required"
                ans.pop("verification", None)
            if last and not already_invalidated("answer", ("answer_verified", "answer_rejected"), last["id"], ah):
                entries.append(make_entry(decision="approval_invalidated", actor="s4", at=at, run_id=run_id,
                                          item_key=key, record="question", answer_sha256=ah,
                                          target={"scope": "answer", "old_answer_sha256": last["answer_sha256"],
                                                  "new_answer_sha256": ah, "invalidated_decision": last["id"]}))
    _require_valid(rec, passage)
    return rec, entries


def _require_carry_over_input(record: dict, passage: dict | None) -> None:
    version, rt = record.get("schema_version"), record.get("record_type")
    if version not in STAGING_VERSIONS or rt not in CONTENT_TYPES:
        raise StagingError(f"carry-over applies to 2.2 and 2.3 content records only "
                           f"(schema_version {version!r}, record_type {rt!r})")
    if not isinstance(record.get("item"), dict) or not isinstance(record.get("ingest"), dict):
        raise StagingError("carry-over refused: record has no item / ingest object")
    neutral = copy.deepcopy(record)
    neutral["ingest"]["approvals"] = {}
    if isinstance(neutral["item"].get("review"), dict) and neutral["item"]["review"].get("status") in ("approved",
                                                                                                    "rejected"):
        neutral["item"]["review"] = {"status": "needs_review"}
    ans = neutral["item"].get("answer")
    if isinstance(ans, dict) and ans.get("status") in ("verified", "rejected"):
        ans["status"] = "review_required"
        ans.pop("verification", None)
    errs = validate(neutral, passages={passage["passage_id"]: passage} if passage else None)
    if errs:
        raise StagingError("carry-over refused, record is not valid: " + "; ".join(errs))


# ------------------------------------------------------------------ workspace (I/O)

class S4Workspace:
    """Registry + decision log of one source, opened under data_dir/locks/pipeline.lock.

        with S4Workspace(data_dir, "src_vocabulary") as ws:
            res = ws.resolve(candidates)          # registry saved atomically
            ws.decide_identity(i, "same_item", actor="user:me", target_key=k)

    Every change is saved before the method returns: registry first (atomic replace), then its decision
    line(s) appended. Nothing is written if a check fails."""

    def __init__(self, data_dir: str | Path, source_id: str, *, lock_wait_s: float = 0.0,
                 recover_stale_lock: bool = False):
        self.data_dir = Path(data_dir)
        self.source_id = validate_source_id(source_id)
        self.registry_file = registry_path(self.data_dir, source_id)
        self.log_file = log_path(self.data_dir, source_id)
        self._lock = _pipeline_lock(self.data_dir)
        self._wait, self._recover = lock_wait_s, recover_stale_lock
        self.registry: Registry | None = None
        self.run_id = random_id("s4run")

    def __enter__(self) -> "S4Workspace":
        self._lock.acquire(wait_s=self._wait, recover_stale=self._recover)
        try:
            if self.registry_file.exists():
                self.registry = Registry.from_bytes(self.registry_file.read_bytes(), self.source_id)
            else:
                self.registry = Registry.new(self.source_id)
            read_log(self.log_file)                            # refuse to work on a broken log
        except BaseException:
            self._lock.release()
            raise
        return self

    def __exit__(self, *exc) -> None:
        self.registry = None
        self._lock.release()

    def _check_open(self):
        if self.registry is None:
            raise StagingError("workspace is not open (use it as a context manager)")

    def _commit(self, entries: list[dict]) -> list[dict]:
        _write_atomic(self.registry_file, self.registry.to_bytes())
        return log_append(self.log_file, entries) if entries else []

    def decisions(self) -> list[dict]:
        self._check_open()
        return read_log(self.log_file)

    def resolve(self, candidates: list[Candidate], *, now: str | None = None) -> list[Resolution]:
        self._check_open()
        res = self.registry.resolve_run(candidates, run_id=self.run_id, now=now or _now())
        self._commit([])
        return res

    def register_draft(self, candidate: Candidate, *, now: str | None = None) -> dict:
        self._check_open()
        ids = self.registry.register_draft(candidate, run_id=self.run_id, now=now or _now())
        self._commit([])
        return ids

    def decide_identity(self, proposal: int, decision: str, *, actor: str, target_key: str | None = None,
                        at: str | None = None, note: str | None = None) -> dict:
        self._check_open()
        _require_user(actor)
        at = at or _now()
        kind = {"same_item": "identity_same_item", "different_item": "identity_different_item",
                "defer": "identity_deferred"}.get(decision)
        if kind is None:
            raise StagingError(f"unknown identity decision {decision!r}")
        p = self.registry.data["proposals"][proposal] if 0 <= proposal < len(self.registry.data["proposals"]) else None
        if p is None:
            raise StagingError(f"no proposal #{proposal}")
        e = make_entry(decision=kind, actor=actor, at=at, run_id=self.run_id, item_key=p["candidate"],
                       record="question" if p["evidence"]["kind"] in QUESTION_TYPES else "passage",
                       target={"proposal": proposal, "target_key": target_key}, note=note)
        out = self.registry.decide_identity(proposal, decision, decision_id=e["id"], now=at, target_key=target_key)
        e["target"]["ids"] = out["ids"]
        self._commit([e])
        return out

    def promote_draft(self, draft_record: dict, promoted: dict, *, actor: str, at: str | None = None,
                      passages: Mapping[str, dict] | None = None, note: str | None = None) -> dict:
        """User promotion of a draft into a normal record (§6.4): the promoted record must be a valid
        2.2 content record whose IDs are the draft entry's IDs; logged as `draft_promoted` with the new
        content hash. Returns the IDs."""
        self._check_open()
        _require_user(actor)
        if draft_record.get("record_type") != "draft":
            raise StagingError("not a draft record")
        errs = validate(promoted, passages=passages)
        if errs:
            raise StagingError("promoted record is not valid: " + "; ".join(errs))
        if promoted["record_type"] not in CONTENT_TYPES:
            raise StagingError("a draft is promoted into a content record")
        dkey, nkey = draft_record["ingest"]["item_key"], promoted["ingest"]["item_key"]
        entry = self.registry.entry(dkey)
        if entry is None:
            raise StagingError(f"no registry entry for draft {dkey!r}")
        item = promoted["item"]
        want = {"item_id": item[_ID_FIELD[item["kind"]]], "option_ids": [o["option_id"] for o in item.get("options", [])]}
        have = {"item_id": entry[_ID_FIELD[entry["kind"]]], "option_ids": [o["option_id"] for o in entry.get("options", [])]}
        if want != have or entry["kind"] != item["kind"]:
            raise StagingError("promoted record must carry the draft entry's IDs (kind, item id, option ids by slot)")
        at = at or _now()
        e = make_entry(decision="draft_promoted", actor=actor, at=at, run_id=self.run_id, item_key=nkey,
                       record="draft", content_sha256=content_sha256(item),
                       target={"from": dkey, "to": nkey}, note=note)
        try:
            ids = self.registry.promote_draft(dkey, nkey)
        except RegistryError as x:
            raise StagingError(str(x))
        self._commit([e])
        return ids

    def split_draft(self, draft_record: dict, parts: list[Candidate], *, actor: str, at: str | None = None,
                    note: str | None = None) -> list[Resolution]:
        """User split of a draft into several items (§6.4): each part gets new IDs through the registry
        (every part key must be new); the draft entry, if any, is retired (never deleted); one
        `draft_split` line lists the parts."""
        self._check_open()
        _require_user(actor)
        if draft_record.get("record_type") != "draft":
            raise StagingError("not a draft record")
        if len(parts) < 2:
            raise StagingError("a split needs at least two parts")
        dkey = draft_record["ingest"]["item_key"]
        for c in parts:
            if self.registry.entry(c.item_key) is not None:
                raise StagingError(f"split part key {c.item_key!r} already has an entry")
        at = at or _now()
        res = self.registry.resolve_run(parts, run_id=self.run_id, now=at)
        if any(r.outcome != "new" for r in res):
            raise StagingError(f"split parts must be new items, got {[r.outcome for r in res]}")
        if self.registry.entry(dkey) is not None:
            self.registry.retire(dkey, "draft_split")
        e = make_entry(decision="draft_split", actor=actor, at=at, run_id=self.run_id, item_key=dkey,
                       record="draft", target={"from": dkey, "parts": [r.item_key for r in res],
                                               "ids": [r.ids for r in res]}, note=note)
        self._commit([e])
        return res

    def record_attestation(self, attestation: dict) -> bool:
        """Append a user verification attestation (design R-4) to this source's attestation file, under the
        pipeline lock. Evidence only: it writes no decision line, changes no record and approves nothing.
        Returns False if the identical attestation is already recorded."""
        self._check_open()
        if (attestation.get("scope") or {}).get("source_id") != self.source_id:
            raise StagingError("the attestation's scope.source_id is not this workspace's source")
        try:
            return append_attestation(attestation_path(self.data_dir, self.source_id), attestation)
        except AttestationError as x:
            raise StagingError(str(x))

    def apply(self, entries: list[dict]) -> list[dict]:
        """Append decision lines produced by the pure functions (approvals, invalidation, carry-over)."""
        self._check_open()
        for e in entries:
            parse_item_key(e["item_key"])
        return log_append(self.log_file, entries)

    def carry_over(self, record: dict, passage: dict | None = None) -> dict:
        """§6.8 carry-over for a re-run record; identity must be settled first (§4.5).

        The item key is checked against the registry's key grammar before anything else, so a key the
        registry cannot hold (e.g. a DOCX `g…|q…` locator before Registry v2) is refused with no file
        written: `apply` would refuse its decision lines anyway, but with no lines an empty log was created."""
        self._check_open()
        key = (record.get("ingest") or {}).get("item_key") if isinstance(record, dict) else None
        try:
            parse_item_key(key)
        except RegistryError as x:
            raise StagingError(f"carry-over refused: {x}")
        if self.registry.open_proposals(key):
            raise StagingError("identity of this item is still open; decide the identity proposal first")
        rec, entries = carry_over(record, read_log(self.log_file), passage, run_id=self.run_id)
        self.apply(entries)
        return rec
