"""DOCX decision log, line format `teps-s4-decisions-docx/1` (REGISTRY_V2_FINAL_SPEC.md rev. 2, §6, DL-1…DL-7).

A line has the 15 fields of the OCR log (`pipeline.s4_decisions.FIELDS`) plus `item_id` and `line_format`. Canonical
JSON, the `prev_line_sha256` chain and GENESIS are the OCR rules, reused by import; `pipeline/s4_decisions.py` is not
changed. The OCR reader refuses a DOCX line (extra fields) and this reader refuses an OCR line (missing fields), so
the two logs cannot be confused (DL-1, E-19).

- DL-2: every item decision carries a non-null `item_id`; only the document-level kinds of DL-5 carry `null`.
- DL-4: decisions are selected by `item_id` only; this module offers no lookup by `item_key`.
- DL-7: `is_noop` recognises a user decision identical to the item's latest effective decision.
- DL-3 (registry and staging-record cross-checks) is done by `pipeline.docx_workspace`, which has the registry.
- DOCX_ITEM_KINDS (REGISTRY_V2_RISK_REMEDIATION.md §2.3): item lines are limited to the kinds DOCX writes (E-35);
  the v1 rules are still applied first, by import (option B), and pinned by tests/test_docx_v1_contract.py.
- DL-5 targets (spec rev. 3.2 §6.3): every target key is required, `assigned_ids` of `reconciliation_confirmed`
  included; on reading, `assigned_ids` of `reconciliation_confirmed` and `chain_decided` must pass rules 3 and 4
  (form, prefix, option count where the line itself shows it, no ID twice in the line), otherwise E-38. The rules that
  need the registry (1, 2, 5, 6) are checked at replay and application.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

from pipeline.docx_integrity import assigned_shape_problems
from pipeline.s4_decisions import ACTOR, DEC_ID, FIELDS, GENESIS, SHA, _entry_problems
from pipeline.s4_registry import random_id, validate_source_id

__all__ = ["DOC_KINDS", "DOCX_ITEM_KINDS", "DocxLogError", "FIELDS_DOCX", "LINE_FORMAT", "append_docx_log",
           "docx_log_path", "document_line", "is_noop", "line_from_entry", "lines_for_item", "read_docx_log"]

LINE_FORMAT = "teps-s4-decisions-docx/1"
FIELDS_DOCX = FIELDS + ("item_id", "line_format")
ITEM_ID = re.compile(r"^(rdp|rdq)_[0-9A-HJKMNP-TV-Z]{26}$")
DOC_KINDS = {
    "reconciliation_confirmed": ("plan_id", "plan_sha256", "registry_sha256", "plan", "assigned_ids"),
    "reconciliation_rejected": ("plan_id", "plan_sha256", "registry_sha256"),
    "document_accepted": ("doc_seq", "source_sha256", "document_fingerprint"),
    "census_baseline_set": ("doc_seq", "baseline_sha256", "census"),
    # REGISTRY_V2_RISK_REMEDIATION.md §3.7 / §3.8: a key chain decided or deferred as a whole
    "chain_decided": ("chain_id", "plan_id", "state_sha256", "decisions", "assigned_ids"),
    "chain_deferred": ("chain_id", "state_sha256", "deferred_by"),
}
# REGISTRY_V2_RISK_REMEDIATION.md §2.3: the item kinds DOCX writes. Draft and retirement kinds are named by DL-2 but
# have no DOCX writer yet, so they are excluded until one is implemented and approved.
DOCX_ITEM_KINDS = ("content_approved", "content_rejected", "answer_verified", "answer_rejected", "approval_invalidated",
                   "identity_same_item", "identity_different_item", "identity_deferred",
                   "option_identity_confirmed", "option_identity_rejected")
CONTENT_KINDS = ("content_approved", "content_rejected")
ANSWER_KINDS = ("answer_verified", "answer_rejected")


class DocxLogError(RuntimeError):
    """The DOCX decision log is not a valid, unbroken chain of DOCX lines; nothing is appended (fail-closed)."""


def docx_log_path(root: str | Path, source_id: str) -> Path:
    return Path(root) / "ingest" / "review" / validate_source_id(source_id) / "decisions.jsonl"


def _canonical(line: dict) -> bytes:
    return json.dumps(line, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def line_problems(line: dict, check_prev: bool = True) -> list[str]:
    if not isinstance(line, dict):
        return ["line is not a JSON object"]
    if set(line) != set(FIELDS_DOCX):
        return [f"fields differ from the DOCX format: missing {sorted(set(FIELDS_DOCX) - set(line))}, "
                f"extra {sorted(set(line) - set(FIELDS_DOCX))}"]
    p = []
    if line["line_format"] != LINE_FORMAT:
        p.append(f"line_format must be {LINE_FORMAT!r}")
    kind = line["decision"]
    if kind in DOC_KINDS:
        if line["item_id"] is not None or line["item_key"] is not None or line["record"] != "document":
            p.append(f"{kind} is a document-level decision: item_id and item_key null, record 'document'")
        if not isinstance(line["id"], str) or not DEC_ID.match(line["id"]):
            p.append("invalid id")
        if not isinstance(line["actor"], str) or not line["actor"].startswith("user:") or not ACTOR.match(line["actor"]):
            p.append(f"{kind} can only be taken by a user")
        if not isinstance(line["at"], str) or not line["at"]:
            p.append("missing 'at'")
        t = line["target"]
        if not isinstance(t, dict) or any(k not in t for k in DOC_KINDS[kind]):
            p.append(f"{kind} target needs {list(DOC_KINDS[kind])}" +
                     (" (E-38)" if kind in ("reconciliation_confirmed", "chain_decided") else ""))
        elif kind in ("reconciliation_confirmed", "chain_decided"):
            p += _assigned_reading_problems(kind, t)
        if line["content_sha256"] is not None or line["answer_sha256"] is not None:
            p.append("document-level lines carry no item hashes")
        if check_prev and (not isinstance(line["prev_line_sha256"], str) or not SHA.match(line["prev_line_sha256"])):
            p.append("invalid prev_line_sha256")
        return p
    if not isinstance(line["item_id"], str) or not ITEM_ID.match(line["item_id"]):
        p.append(f"item decision {kind!r} without a valid item_id (DL-2)")
    if line["record"] == "document":
        p.append("record 'document' is only for document-level kinds")
    base = {k: v for k, v in line.items() if k in FIELDS}
    p += _entry_problems(base, check_prev=check_prev)          # the OCR rules, unchanged
    if kind not in DOCX_ITEM_KINDS:
        p.append(f"decision kind {kind!r} is not a DOCX item kind (E-35)")
    return p


def _assigned_reading_problems(kind: str, t: dict) -> list[str]:
    """Rules 3 and 4 of spec rev. 3.2 §6.3 at reading. For reconciliation_confirmed the line's own plan names the
    kind and option count of every new item, so the prefix and length are checked here too."""
    p = assigned_shape_problems(t["assigned_ids"])
    if p or kind != "reconciliation_confirmed":
        return p
    try:
        need = {it["candidate"]["item_key"]: (it["candidate"]["kind"], len(it["candidate"].get("options", [])))
                for it in t["plan"]["items"] if it["level"] in ("new", "new_directive")}
    except (TypeError, KeyError, AttributeError):
        return ["reconciliation_confirmed: target.plan.items is malformed (E-38)"]
    for k, v in t["assigned_ids"].items():
        if k in need:
            kind_, n = need[k]
            if not v["item_id"].startswith({"reading_passage": "rdp_", "reading_question": "rdq_"}.get(kind_, "?")):
                p.append(f"assigned_ids[{k!r}].item_id has the wrong prefix for a {kind_} (E-38)")
            if len(v["option_ids"]) != n:
                p.append(f"assigned_ids[{k!r}] has {len(v['option_ids'])} option IDs, the item has {n} (E-38)")
    return p


def line_from_entry(entry: dict, item_id: str) -> dict:
    """A DOCX line from an entry made by the existing pure functions (`make_entry`, approvals, carry_over)."""
    line = dict(entry)
    line["item_id"] = item_id
    line["line_format"] = LINE_FORMAT
    line["prev_line_sha256"] = None
    errs = line_problems(line, check_prev=False)
    if errs:
        raise ValueError("invalid DOCX decision line: " + "; ".join(errs))
    return line


def document_line(decision: str, *, actor: str, at: str, target: dict, run_id: str | None = None,
                  note: str | None = None, taken_ids=()) -> dict:
    if decision not in DOC_KINDS:
        raise ValueError(f"{decision!r} is not a document-level decision")
    line = {"id": random_id("dec", taken_ids), "at": at, "actor": actor, "run_id": run_id, "item_key": None,
            "record": "document", "decision": decision, "content_sha256": None, "answer_sha256": None,
            "correction": None, "target": target, "reason": None, "s4_version": None, "note": note,
            "prev_line_sha256": None, "item_id": None, "line_format": LINE_FORMAT}
    errs = line_problems(line, check_prev=False)
    if errs:
        raise ValueError("invalid DOCX decision line: " + "; ".join(errs))
    return line


def read_docx_log(path: str | Path) -> list[dict]:
    """Every line, after verifying format and chain; raises DocxLogError on any problem (E-17, E-19, DL-2)."""
    path = Path(path)
    if not path.exists():
        return []
    raw = path.read_bytes()
    if raw and not raw.endswith(b"\n"):
        raise DocxLogError(f"{path}: last line is incomplete (truncated write?)")
    out, prev, ids = [], GENESIS, set()
    for n, line in enumerate(raw.split(b"\n")[:-1] if raw else [], start=1):
        try:
            e = json.loads(line.decode("utf-8"))
        except Exception as x:
            raise DocxLogError(f"{path}: line {n} is not JSON ({x})")
        errs = line_problems(e)
        if errs:
            raise DocxLogError(f"{path}: line {n}: " + "; ".join(errs))
        if _canonical(e) != line:
            raise DocxLogError(f"{path}: line {n} is not in canonical form (edited?)")
        if e["prev_line_sha256"] != prev:
            raise DocxLogError(f"{path}: line {n} breaks the chain (a line was removed, reordered or changed)")
        if e["id"] in ids:
            raise DocxLogError(f"{path}: line {n} repeats decision id {e['id']}")
        ids.add(e["id"])
        prev = hashlib.sha256(line).hexdigest()
        out.append(e)
    return out


def append_docx_log(path: str | Path, lines: list[dict]) -> list[dict]:
    """Append in one write (flush + fsync), after verifying the existing chain. The caller holds the lock and has
    run every cross-check (DL-3) and the no-op check (DL-7)."""
    path = Path(path)
    existing = read_docx_log(path)
    raw = path.read_bytes() if path.exists() else b""
    prev = hashlib.sha256(raw.split(b"\n")[-2]).hexdigest() if existing else GENESIS
    ids = {e["id"] for e in existing}
    out, buf = [], b""
    for e in lines:
        e = dict(e)
        if e["id"] in ids:
            raise ValueError(f"decision id {e['id']} already in the log")
        ids.add(e["id"])
        e["prev_line_sha256"] = prev
        errs = line_problems(e)
        if errs:
            raise ValueError("invalid DOCX decision line: " + "; ".join(errs))
        b = _canonical(e)
        prev = hashlib.sha256(b).hexdigest()
        buf += b + b"\n"
        out.append(e)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "ab") as f:
        f.write(buf)
        f.flush()
        os.fsync(f.fileno())
    return out


def lines_for_item(lines: list[dict], item_id: str) -> list[dict]:
    """DL-4: the decisions of one item, selected by item_id only (never by item_key)."""
    return [e for e in lines if e["item_id"] == item_id]


def _scope_of(kind: str) -> str | None:
    return "content" if kind in CONTENT_KINDS else "answer" if kind in ANSWER_KINDS else None


def is_noop(lines: list[dict], line: dict) -> bool:
    """DL-7: True when `line` repeats the effective state, so writing it would change nothing.
    - content/answer decision: the item's latest line of that scope (decision or invalidation) is the same
      decision with the same hash;
    - document_accepted: that document is already accepted by an earlier line;
    - census_baseline_set: the latest baseline line names the same baseline hash;
    - reconciliation_*: the plan already has a decision line;
    - chain_decided / chain_deferred: the chain is already decided, or already deferred and deferral is asked again
      (the workspace also compares the recorded decisions and refuses a different one)."""
    kind = line["decision"]
    if kind == "document_accepted":
        return any(e["decision"] == kind and e["target"]["doc_seq"] == line["target"]["doc_seq"] for e in lines)
    if kind == "census_baseline_set":
        last = next((e for e in reversed(lines) if e["decision"] == kind), None)
        return last is not None and last["target"]["baseline_sha256"] == line["target"]["baseline_sha256"]
    if kind in ("chain_decided", "chain_deferred"):
        last = next((e for e in reversed(lines) if e["decision"] in ("chain_decided", "chain_deferred")
                     and e["target"]["chain_id"] == line["target"]["chain_id"]), None)
        return last is not None and (last["decision"] == "chain_decided" or kind == "chain_deferred")
    if kind in ("reconciliation_confirmed", "reconciliation_rejected"):
        return any(e["decision"] in ("reconciliation_confirmed", "reconciliation_rejected")
                   and e["target"]["plan_id"] == line["target"]["plan_id"] for e in lines)
    scope = _scope_of(kind)
    if scope is None:
        return False
    hfield = f"{scope}_sha256"
    kinds = CONTENT_KINDS if scope == "content" else ANSWER_KINDS
    for e in reversed(lines_for_item(lines, line["item_id"])):
        if e["decision"] in kinds:
            return e["decision"] == kind and e[hfield] == line[hfield]
        if e["decision"] == "approval_invalidated" and (e["target"] or {}).get("scope") == scope:
            return False
    return False
