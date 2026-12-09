"""S4 decision log `ingest/review/<source_id>/decisions.jsonl` (spec rev5.2 §6.8).

Append-only JSON lines; every line carries `prev_line_sha256`, the SHA-256 of the previous line's bytes
(without its newline). The first line uses GENESIS. Lines are canonical JSON (sorted keys, compact,
UTF-8), so a line's hash is reproducible from its content.

This module does no locking; `pipeline.s4_staging.S4Workspace` appends under the pipeline lock. An append
first verifies the whole chain and refuses to extend a broken, truncated or edited log (fail closed).

Interpretations (rev5.2 leaves them open; see the ST-2 report): GENESIS = 64 zeros; the hashed bytes of a
line are its UTF-8 bytes without the trailing newline; every line has all fields of §6.8 (unused ones null).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

from pipeline.s4_registry import random_id, validate_source_id

__all__ = ["DECISION_KINDS", "GENESIS", "LogIntegrityError", "append", "log_path", "make_entry", "read_log",
           "verify_log"]

GENESIS = "0" * 64
FIELDS = ("id", "at", "actor", "run_id", "item_key", "record", "decision", "content_sha256", "answer_sha256",
          "correction", "target", "reason", "s4_version", "note", "prev_line_sha256")
RECORDS = ("question", "passage", "draft", "key_entry", "withdrawal", "retirement")
DECISION_KINDS = (
    "content_approved", "content_rejected", "answer_verified", "answer_rejected", "answer_entered",
    "correction_accepted", "correction_rejected", "draft_promoted", "draft_split", "approval_invalidated",
    "option_identity_confirmed", "option_identity_rejected", "identity_same_item", "identity_different_item",
    "identity_deferred", "key_pass_saved", "key_compared", "key_recheck_entered", "key_values_disclosed",
    "key_reevaluated", "key_candidate_set", "key_terminal_set", "key_reopened", "withdraw", "keep", "retire",
)
USER_ONLY = {"content_approved", "content_rejected", "answer_verified", "answer_rejected", "correction_accepted",
             "correction_rejected", "draft_promoted", "draft_split", "option_identity_confirmed",
             "option_identity_rejected", "identity_same_item", "identity_different_item", "identity_deferred",
             "withdraw", "keep", "retire"}
ACTOR = re.compile(r"^(user:[A-Za-z0-9_.-]+|s4|importer)$")
DEC_ID = re.compile(r"^dec_[0-9A-HJKMNP-TV-Z]{26}$")
SHA = re.compile(r"^[0-9a-f]{64}$")


class LogIntegrityError(RuntimeError):
    """The decision log is not a valid, unbroken chain; nothing is appended."""


def log_path(data_dir: str | Path, source_id: str) -> Path:
    return Path(data_dir) / "ingest" / "review" / validate_source_id(source_id) / "decisions.jsonl"


def _line(entry: dict) -> bytes:
    return json.dumps(entry, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def make_entry(*, decision: str, actor: str, at: str, item_key: str | None, record: str, run_id: str | None = None,
               content_sha256: str | None = None, answer_sha256: str | None = None, correction: str | None = None,
               target=None, reason=None, s4_version: str | None = None, note: str | None = None,
               taken_ids=()) -> dict:
    e = {"id": random_id("dec", taken_ids), "at": at, "actor": actor, "run_id": run_id, "item_key": item_key,
         "record": record, "decision": decision, "content_sha256": content_sha256, "answer_sha256": answer_sha256,
         "correction": correction, "target": target, "reason": reason, "s4_version": s4_version, "note": note,
         "prev_line_sha256": None}
    problems = _entry_problems(e, check_prev=False)
    if problems:
        raise ValueError("invalid decision entry: " + "; ".join(problems))
    return e


def _entry_problems(e: dict, check_prev: bool = True) -> list[str]:
    p = []
    if not isinstance(e, dict):
        return ["line is not a JSON object"]
    if set(e) != set(FIELDS):
        p.append(f"fields differ from §6.8: missing {sorted(set(FIELDS) - set(e))}, extra {sorted(set(e) - set(FIELDS))}")
        return p
    if not isinstance(e["id"], str) or not DEC_ID.match(e["id"]):
        p.append(f"invalid id {e['id']!r}")
    if not isinstance(e["actor"], str) or not ACTOR.match(e["actor"]):
        p.append(f"invalid actor {e['actor']!r}")
    if e["decision"] not in DECISION_KINDS:
        p.append(f"unknown decision kind {e['decision']!r}")
    elif e["decision"] in USER_ONLY and not str(e["actor"]).startswith("user:"):
        p.append(f"{e['decision']} can only be taken by a user")
    if e["record"] not in RECORDS:
        p.append(f"invalid record kind {e['record']!r}")
    if not isinstance(e["at"], str) or not e["at"]:
        p.append("missing 'at'")
    for h in ("content_sha256", "answer_sha256"):
        if e[h] is not None and (not isinstance(e[h], str) or not SHA.match(e[h])):
            p.append(f"invalid {h}")
    if check_prev and (not isinstance(e["prev_line_sha256"], str) or not SHA.match(e["prev_line_sha256"])):
        p.append("invalid prev_line_sha256")
    return p


def read_log(path: str | Path) -> list[dict]:
    """All entries, after verifying the chain; raises LogIntegrityError on any problem."""
    path = Path(path)
    if not path.exists():
        return []
    raw = path.read_bytes()
    if raw and not raw.endswith(b"\n"):
        raise LogIntegrityError(f"{path}: last line is incomplete (truncated write?)")
    out, prev, ids = [], GENESIS, set()
    for n, line in enumerate(raw.split(b"\n")[:-1] if raw else [], start=1):
        try:
            e = json.loads(line.decode("utf-8"))
        except Exception as x:
            raise LogIntegrityError(f"{path}: line {n} is not JSON ({x})")
        problems = _entry_problems(e)
        if problems:
            raise LogIntegrityError(f"{path}: line {n}: " + "; ".join(problems))
        if _line(e) != line:
            raise LogIntegrityError(f"{path}: line {n} is not in canonical form (edited?)")
        if e["prev_line_sha256"] != prev:
            raise LogIntegrityError(f"{path}: line {n} breaks the chain (a line was removed, reordered or changed)")
        if e["id"] in ids:
            raise LogIntegrityError(f"{path}: line {n} repeats decision id {e['id']}")
        ids.add(e["id"])
        prev = hashlib.sha256(line).hexdigest()
        out.append(e)
    return out


def verify_log(path: str | Path) -> list[str]:
    try:
        read_log(path)
        return []
    except LogIntegrityError as e:
        return [str(e)]


def append(path: str | Path, entries: list[dict]) -> list[dict]:
    """Append entries (from make_entry) in order; returns them with prev_line_sha256 filled in.
    The caller holds the pipeline lock."""
    path = Path(path)
    existing = read_log(path)
    raw = path.read_bytes() if path.exists() else b""
    prev = hashlib.sha256(raw.split(b"\n")[-2]).hexdigest() if existing else GENESIS
    ids = {e["id"] for e in existing}
    out, buf = [], b""
    for e in entries:
        e = dict(e)
        if e["id"] in ids:
            raise ValueError(f"decision id {e['id']} already in the log")
        ids.add(e["id"])
        e["prev_line_sha256"] = prev
        problems = _entry_problems(e)
        if problems:
            raise ValueError("invalid decision entry: " + "; ".join(problems))
        line = _line(e)
        prev = hashlib.sha256(line).hexdigest()
        buf += line + b"\n"
        out.append(e)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "ab") as f:
        f.write(buf)
        f.flush()
        os.fsync(f.fileno())
    return out
