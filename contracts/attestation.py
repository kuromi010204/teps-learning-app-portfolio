"""User verification attestations (Staging Schema 2.3 design R-4, decision S-08). Pure functions, no I/O.

Three things are kept apart:
  1. source evidence      what the document contains (DOCX: ingest.answer_source, the marked option);
  2. user verification    the user's statement that the answers were checked against an outside source
                          (Weekly TEPS: the official answer keys) -> an attestation (this module);
  3. formal approval      the per-question, hash-bound `answer_verified` decision (pipeline.s4_staging).
An attestation never sets a status, is not a decision and is not part of any content or answer hash. Its
`attestation_id` is derived from its content, so an attestation cannot be changed without becoming another
attestation. The statement is stored verbatim (no Unicode normalisation), and optional fields (`checked_at`,
`official_reference`, `supersedes`) are present only when supplied: nothing is filled in by the system.
"""

from __future__ import annotations

import hashlib
import json
import re
from functools import lru_cache
from pathlib import Path

from jsonschema import Draft202012Validator

from contracts.hashes import canonical_json

__all__ = ["AttestationError", "attestation_id", "attestation_note", "attestation_problems", "build_attestation",
           "canonical_line", "sheet_sha256"]

SCHEMA_FILE = Path(__file__).resolve().parents[1] / "schemas" / "attestation.schema.json"
_QID = re.compile(r"^(rdq|vcq)_[0-9A-HJKMNP-TV-Z]{26}$")
_OID = re.compile(r"^opt_[0-9A-HJKMNP-TV-Z]{26}$")
_SHA = re.compile(r"^[0-9a-f]{64}$")


class AttestationError(ValueError):
    """An attestation or its sheet was refused."""


@lru_cache(maxsize=1)
def _validator() -> Draft202012Validator:
    return Draft202012Validator(json.loads(SCHEMA_FILE.read_text(encoding="utf-8")))


def canonical_line(obj: dict) -> bytes:
    """Byte-faithful canonical JSON (sorted keys, compact, UTF-8, no NFC): the stored form and the ID input."""
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def attestation_id(attestation: dict) -> str:
    """`att_` + SHA-256 of the canonical attestation without `attestation_id`."""
    body = {k: v for k, v in attestation.items() if k != "attestation_id"}
    return "att_" + hashlib.sha256(canonical_line(body)).hexdigest()


def sheet_sha256(rows: list[dict]) -> str:
    """SHA-256 of the verification sheet shown to the user: the list, in the order shown, of
    [question_id, answer_option_id, answer_sha256] (one row per question)."""
    if not isinstance(rows, list) or not rows:
        raise AttestationError("a verification sheet needs at least one row")
    seen, out = set(), []
    for r in rows:
        if not isinstance(r, dict) or set(r) != {"question_id", "answer_option_id", "answer_sha256"}:
            raise AttestationError("a sheet row is {question_id, answer_option_id, answer_sha256}")
        if not (isinstance(r["question_id"], str) and _QID.match(r["question_id"])
                and isinstance(r["answer_option_id"], str) and _OID.match(r["answer_option_id"])
                and isinstance(r["answer_sha256"], str) and _SHA.match(r["answer_sha256"])):
            raise AttestationError(f"invalid sheet row {r!r}")
        if r["question_id"] in seen:
            raise AttestationError(f"question {r['question_id']} appears twice on the sheet")
        seen.add(r["question_id"])
        out.append([r["question_id"], r["answer_option_id"], r["answer_sha256"]])
    return hashlib.sha256(canonical_json(out)).hexdigest()


def attestation_problems(attestation: dict, sheet: list[dict] | None = None) -> list[str]:
    """Schema errors, a wrong `attestation_id`, and (with `sheet`) a sheet that is not the attested one."""
    errs = [f"schema: {'/'.join(map(str, e.absolute_path)) or '<root>'}: {e.message}"
            for e in _validator().iter_errors(attestation)]
    if errs:
        return errs
    if attestation["attestation_id"] != attestation_id(attestation):
        errs.append("attestation_id does not match the attestation content (changed after it was made?)")
    if attestation.get("supersedes") == attestation["attestation_id"]:
        errs.append("an attestation cannot supersede itself")
    if sheet is not None:
        try:
            if sheet_sha256(sheet) != attestation["sheet_sha256"]:
                errs.append("sheet_sha256 does not match the given sheet")
        except AttestationError as x:
            errs.append(str(x))
        if len(sheet) != attestation["scope"]["item_count"]:
            errs.append(f"scope.item_count {attestation['scope']['item_count']} != {len(sheet)} sheet rows")
    return errs


def build_attestation(*, scope: dict, sheet: list[dict], statement: str, stated_by: str, stated_at: str,
                      checked_at: str | None = None, official_reference: str | None = None,
                      supersedes: str | None = None) -> dict:
    """A new attestation for `sheet` (the rows shown to the user). Only supplied optional fields appear."""
    att = {"kind": "answer_key_crosscheck", "scope": dict(scope), "sheet_sha256": sheet_sha256(sheet),
           "statement": statement, "basis": "user_crosscheck_official_weekly_keys", "stated_by": stated_by,
           "stated_at": stated_at}
    for k, v in (("checked_at", checked_at), ("official_reference", official_reference),
                 ("supersedes", supersedes)):
        if v is not None:
            att[k] = v
    att["attestation_id"] = attestation_id(att)
    errs = attestation_problems(att, sheet)
    if errs:
        raise AttestationError("invalid attestation: " + "; ".join(errs))
    return att


def attestation_note(att_id: str) -> str:
    """The decision-log `note` of an `answer_verified` decision that relied on the attestation."""
    if not isinstance(att_id, str) or not re.fullmatch(r"att_[0-9a-f]{64}", att_id):
        raise AttestationError(f"invalid attestation id {att_id!r}")
    return canonical_json({"attestation": att_id}).decode("utf-8")
