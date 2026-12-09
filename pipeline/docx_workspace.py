"""DOCX workspace (REGISTRY_V2_FINAL_SPEC.md rev. 2, §6.2, §7, §8, §9; WS-1…WS-9, WS-2a, DL-3, DL-7, CB-1…CB-7).

A separate class for DOCX sources; the OCR `pipeline.s4_staging.S4Workspace` is not modified and keeps refusing
DOCX keys. Everything here works only on a DOCX data root given by the caller (tests: temp directories).

Write order for EVERY action that appends to the DOCX log, and for every registry change (§7.2 as amended by
REGISTRY_V2_RISK_REMEDIATION.md §1.5): verify (including: the checkpoint equals the log tip) -> backup (write-once
snapshot) -> append decision lines -> write the registry atomically with `log_checkpoint` advanced to the new tip.
Content, answer and invalidation lines have no other registry effect, but they still advance the checkpoint (DL-8).

On open (§1.5): the checkpoint must name a prefix of the log, else refuse (E-28). Lines after the checkpoint are the
tail of a crash between the log and the registry write: their effects are re-applied idempotently (E-27), identified
by decision ID, and the checkpoint is advanced. The decision-ID reference check stays as a second test.

Key chains (§3): a proposal with a `chain_id` is never decided individually (E-32); `decide_chain` decides or
defers the whole chain in one action (`chain_decided` / `chain_deferred` plus one identity line per proposal). On
restart a logged chain line is re-applied from the chain record created by the earlier plan line PLUS the line's
target, after the chain checks of spec rev. 3.2 §6.3 (E).

Supersession and integrity (spec rev. 3.2 §6.3, §7.4; `pipeline.docx_integrity`):
- a plan with supersession targets is confirmed only with a one-time challenge issued by `issue_challenge` after
  the full display (`pipeline.docx_confirm_cli`), bound to source_id, plan_sha256, supersedes_sha256,
  supersedes_count and registry_sha256, held only in this open workspace's memory, valid for 10 minutes on a
  monotonic clock, consumed before it is checked (so it is spent whatever the outcome); an `interactive` flag never
  replaces it, and a caller without an interactive terminal is refused (E-38);
- the A6 plan checks run at confirmation and when a logged confirmation is re-applied (E-38; registry state E-14);
- `assigned_ids` follow rules 1-6, and new IDs avoid the reserved set: registry IDs (retired included), every ID
  named by the decision log, every ID named by a recorded attestation.
The challenge defends against API misuse and mistakes; it is not a security boundary against malicious local code.

LIMITATIONS (§1.7, not solved): a crash after the log write followed by a cut of exactly those lines is not
detected; neither is a registry and log replaced together by an older consistent pair.
"""

from __future__ import annotations

import copy
import hashlib
import importlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from contracts.attestation import AttestationError, attestation_problems
from contracts.hashes import answer_sha256, canonical_json, content_sha256
from contracts.validate import validate
from pipeline.docx_decisions import (DOC_KINDS, DocxLogError, append_docx_log, docx_log_path, document_line,
                                     is_noop, line_from_entry, lines_for_item, read_docx_log)
from pipeline.docx_integrity import (DocxIntegrityError, check_assigned, check_chain_line, plan_has_targets,
                                     required_for_plan, reserved_ids, supersedes_values, verify_confirmed_target,
                                     verify_plan)
from pipeline.docx_matching import (AUTO_LEVELS, apply_plan, assign_ids, chain_state_sha256, compute_plan,
                                    decide_chain, decide_proposal, reject_plan)
from pipeline.docx_registry import (ID_FIELD, DocxRegistry, DocxRegistryError, census_sha256, docx_registry_path,
                                    scan_duplicate_sources, validate_docx_source_id)
from pipeline.fingerprints import _pipeline_lock, _write_atomic
from pipeline.s4_attestations import append_attestation, attestation_path, read_attestations
from pipeline.s4_decisions import GENESIS, make_entry
from pipeline.s4_registry import random_id
from pipeline.s4_staging import _require_user, carry_over as ocr_carry_over

__all__ = ["DocxWorkspace", "DocxWorkspaceError", "archive_docx_source_artifacts", "carry_over_docx",
           "checkpoint_problem", "check_root"]

REPO_ROOT = Path(__file__).resolve().parents[1]
_FAULT_HOOK = None                                   # tests only: callable(point) raising to simulate a crash
IDENTITY_KINDS = ("identity_same_item", "identity_different_item", "identity_deferred")
CHALLENGE_TTL_S = 600.0                              # user decision 2026-11-22: 10 minutes
_monotonic = time.monotonic                          # tests may replace it to advance the clock


def _interactive_terminal() -> bool:
    """True only when standard input and output are both an interactive terminal (spec rev. 3.2 §7.4.2 steps 1, 7)."""
    try:
        return bool(sys.stdin and sys.stdin.isatty() and sys.stdout and sys.stdout.isatty())
    except (AttributeError, ValueError, OSError):
        return False


def confirmation_phrase(supersedes_count: int, plan_sha256: str) -> str:
    """The phrase the user types (user decision 2026-11-22): `supersede <supersedes_count> <first 12 of plan_sha256>`."""
    return f"supersede {supersedes_count} {plan_sha256[:12]}"


def _fault(point: str) -> None:
    if _FAULT_HOOK is not None:
        _FAULT_HOOK(point)


class DocxWorkspaceError(RuntimeError):
    """A DOCX workspace operation was refused; nothing was written."""


def _now() -> str:
    from pipeline.s4_staging import _now as now
    return now()


# ------------------------------------------------------------------ data root checks (WS-2, WS-2a)

def _git_config(key: str) -> str | None:
    try:
        out = subprocess.run(["git", "config", "--get", key], cwd=REPO_ROOT, capture_output=True, timeout=10)
        return out.stdout.decode().strip() or None if out.returncode == 0 else None
    except Exception:
        return None


def configured_teps_data_dir() -> str | None:
    return os.environ.get("TEPS_DATA_DIR") or _git_config("teps.dataDir")


def configured_docx_root() -> str | None:
    """The DOCX root the guard would protect (G-1b configuration names)."""
    return os.environ.get("TEPS_DOCX_DATA_DIR") or _git_config("teps.docxDataDir")


def _within(a: Path, b: Path) -> bool:
    return a == b or b in a.parents


def check_root(root, *, test_mode: bool) -> Path:
    """WS-2 / E-21 and WS-2a / E-31. Returns the resolved root or raises DocxWorkspaceError."""
    if root is None:
        raise DocxWorkspaceError("no DOCX data root given (NI-2 is decided by the user; there is no default)")
    p = Path(root).resolve()
    if not p.is_dir():
        raise DocxWorkspaceError(f"DOCX data root {p} is not an existing directory")
    if _within(p, REPO_ROOT) or _within(REPO_ROOT, p):
        raise DocxWorkspaceError("the DOCX data root must be outside the repository")
    tdd = configured_teps_data_dir()
    if tdd:
        t = Path(tdd).resolve()
        if _within(p, t) or _within(t, p):
            raise DocxWorkspaceError("the DOCX data root must not be, contain or lie inside TEPS_DATA_DIR (D-16)")
    if any("onedrive" in part.lower() for part in p.parts):
        raise DocxWorkspaceError("the DOCX data root must not be inside OneDrive")
    for var in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        v = os.environ.get(var)
        if v and _within(p, Path(v).resolve()):
            raise DocxWorkspaceError("the DOCX data root must not be inside OneDrive")
    if not test_mode:
        g = configured_docx_root()
        if not g or Path(g).resolve() != p:
            raise DocxWorkspaceError("the guard is not configured for this DOCX root (TEPS_DOCX_DATA_DIR / "
                                     "teps.docxDataDir); real DOCX work is refused (WS-2a)")
        guard = importlib.import_module("tools.guard.check_data_policy")
        if not hasattr(guard, "resolve_docx_fingerprints"):
            raise DocxWorkspaceError("the guard has no DOCX fingerprint layer (G-1 not installed); real DOCX work "
                                     "is refused (WS-2a)")
    return p


# ------------------------------------------------------------------ carry-over adapter (§6.2)

def _item_id(record: dict) -> str:
    item = record.get("item") or {}
    return item.get(ID_FIELD.get(item.get("kind"), ""), "")


def carry_over_docx(record: dict, docx_lines: list[dict], passage: dict | None = None, *, run_id: str | None = None,
                    at: str | None = None) -> tuple[dict, list[dict]]:
    """DL-4: the item's decisions are selected by item_id only. The existing, unmodified OCR `carry_over` then runs
    on in-memory copies whose item_key is the record's current key (the log is never changed), so the D-21 rule is
    reused byte for byte. Returned invalidation lines are converted to the DOCX format."""
    iid = _item_id(record)
    key = record["ingest"]["item_key"]
    mine = [dict(line, item_key=key) for line in lines_for_item(docx_lines, iid)]
    rec, entries = ocr_carry_over(record, mine, passage, run_id=run_id, at=at)
    return rec, [line_from_entry(e, iid) for e in entries]


# ------------------------------------------------------------------ write-once helpers

def _sha_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _log_state(raw_log: bytes) -> tuple[int, str]:
    """(line count, SHA-256 of the last line) of a DOCX log's bytes; (0, GENESIS) when empty."""
    lines = raw_log.split(b"\n")[:-1] if raw_log else []
    return len(lines), (_sha_bytes(lines[-1]) if lines else GENESIS)


def checkpoint_problem(checkpoint: dict, raw_log: bytes) -> str | None:
    """DL-8 / invariant 5: None when `checkpoint` names a prefix of the log, else the E-28 reason."""
    lines = raw_log.split(b"\n")[:-1] if raw_log else []
    n, tip = checkpoint["lines"], checkpoint["tip_sha256"]
    if n == 0:
        return None if tip == GENESIS else "the checkpoint names no line but its tip is not GENESIS (E-28)"
    if len(lines) < n:
        return f"the log has {len(lines)} lines, fewer than the checkpoint's {n}: truncated or replaced (E-28)"
    if _sha_bytes(lines[n - 1]) != tip:
        return f"log line {n} does not match the checkpoint tip: edited or replaced (E-28)"
    return None


def _write_once(path: Path, data: bytes) -> bool:
    if path.exists():
        if path.read_bytes() != data:
            raise DocxWorkspaceError(f"{path} exists with different content; nothing is overwritten")
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "xb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    return True


# ------------------------------------------------------------------ the workspace

class DocxWorkspace:
    def __init__(self, root, source_id: str, *, test_mode: bool = False, lock_wait_s: float = 0.0,
                 recover_stale_lock: bool = False, ocr_source_ids=()):
        self._root_arg, self.source_id = root, source_id
        self.test_mode, self._wait, self._recover = test_mode, lock_wait_s, recover_stale_lock
        self._ocr_ids = tuple(ocr_source_ids)
        self.registry: DocxRegistry | None = None
        self.lines: list[dict] = []
        self.run_id = random_id("s4run")
        self.recovered: list[str] = []
        self._challenges: dict[str, dict] = {}       # memory only (§7.4.2 step 3); never written or logged
        self._attestations: list[dict] = []

    # -------------------------------------------------------------- paths
    @property
    def registry_file(self) -> Path:
        return docx_registry_path(self.root, self.source_id)

    @property
    def log_file(self) -> Path:
        return docx_log_path(self.root, self.source_id)

    @property
    def attestation_file(self) -> Path:
        return attestation_path(self.root, self.source_id)

    def staging_path(self, doc_seq: int, item_id: str) -> Path:
        return self.root / "ingest" / "staging" / self.source_id / str(doc_seq) / f"{item_id}.json"

    # -------------------------------------------------------------- open / close (WS-1)
    def __enter__(self) -> "DocxWorkspace":
        self.root = check_root(self._root_arg, test_mode=self.test_mode)
        validate_docx_source_id(self.source_id, ocr_source_ids=self._ocr_ids)
        self._lock = _pipeline_lock(self.root)
        self._lock.acquire(wait_s=self._wait, recover_stale=self._recover)
        try:
            reg = DocxRegistry.from_bytes(self.registry_file.read_bytes(), self.source_id) \
                if self.registry_file.exists() else DocxRegistry.new(self.source_id)
            raw_log = self.log_file.read_bytes() if self.log_file.exists() else b""
            lines = read_docx_log(self.log_file)
            self._attestations = read_attestations(self.attestation_file)
            problem = checkpoint_problem(reg.data["log_checkpoint"], raw_log)
            if problem:
                raise DocxWorkspaceError(f"decision log and registry checkpoint disagree: {problem}; restore from a "
                                         "verified backup by explicit user action")
            self._check_refs(reg, lines)
            reg = self._recover_effects(reg, lines, raw_log)
            self._check_census(reg, lines)
            self.registry, self.lines = reg, lines
        except BaseException:
            self._lock.release()
            raise
        return self

    def __exit__(self, *exc) -> None:
        self.registry = None
        self._challenges.clear()                     # closing the workspace discards every challenge
        self._lock.release()

    def _check_open(self):
        if self.registry is None:
            raise DocxWorkspaceError("workspace is not open (use it as a context manager)")

    @staticmethod
    def _check_refs(reg: DocxRegistry, lines: list[dict]) -> None:
        """Every decision the registry names must be in the log (E-28 without DL-8: a log cut below a recorded
        effect, or edited, is refused)."""
        ids = {e["id"] for e in lines}
        refs = []
        d = reg.data
        refs += [x["accepted_by_decision"] for x in d["documents"] if x["accepted_by_decision"]]
        if d.get("census_baseline"):
            refs.append(d["census_baseline"]["set_by_decision"])
        refs += [p["decision"] for p in d["plans"]]
        refs += [p["decision"] for p in d["proposals"] if p.get("decision")]
        refs += [h["via"] for e in d["entries"].values() for h in e["key_history"] if h["via"].startswith("dec_")]
        refs += [c["decision"] for c in d["chains"] if c["decision"]]
        missing = sorted(set(refs) - ids)
        if missing:
            raise DocxWorkspaceError(f"registry names decisions missing from the log {missing[:3]}: the log was "
                                     "truncated or edited; restore from a verified backup (E-28)")

    def _recover_effects(self, reg: DocxRegistry, lines: list[dict], raw_log: bytes) -> DocxRegistry:
        """E-27: re-apply the effects of the lines after the checkpoint (crash after the log write, §7.2 step 3),
        idempotently and keyed by decision ID, then advance the checkpoint (backup -> registry). Lines up to the
        checkpoint are in the registry by definition and are not re-applied. A conflict refuses to open."""
        try:
            return self._reapply_tail(reg, lines, raw_log)
        except DocxIntegrityError as x:
            raise DocxWorkspaceError(f"re-applying the log after the checkpoint is refused, {x.code}: {x}; refusing "
                                     "to open; restore from a verified backup by explicit user action")
        except (DocxRegistryError, KeyError, TypeError, ValueError) as x:
            raise DocxWorkspaceError(f"re-applying the log after the checkpoint conflicts with the registry (E-27): "
                                     f"{x}; refusing to open")

    def _reapply_tail(self, reg: DocxRegistry, lines: list[dict], raw_log: bytes) -> DocxRegistry:
        start = reg.data["log_checkpoint"]["lines"]
        cur = reg
        last_by_proposal = {}
        last_census = None
        for e in lines:
            t = e["target"] if isinstance(e["target"], dict) else {}
            if e["decision"] in IDENTITY_KINDS + ("option_identity_confirmed", "option_identity_rejected") \
                    and "proposal_id" in t and "chain_id" not in t:
                if e["decision"] in IDENTITY_KINDS:
                    last_by_proposal[t["proposal_id"]] = e
            elif e["decision"] == "census_baseline_set":
                last_census = e
        applied = []
        for i in range(start, len(lines)):
            e = lines[i]
            t = e["target"] if isinstance(e["target"], dict) else {}
            k = e["decision"]
            if k == "reconciliation_confirmed" and not any(p["plan_id"] == t["plan_id"] for p in cur.data["plans"]):
                plan = verify_confirmed_target(t)                                   # A6 items 1-5 (E-38)
                if plan["registry_sha256"] != cur.sha256():                         # A6 item 6 (E-14)
                    raise DocxIntegrityError("E-14", "the logged plan was computed on another registry state than "
                                                     "the one established by the earlier lines")
                reserved = reserved_ids(cur.data, lines[:i], self._attestations)
                cur = DocxRegistry(apply_plan(cur, plan, decision_id=e["id"], assigned=t.get("assigned_ids"),
                                              run_id=e["run_id"], now=e["at"], reserved=reserved))
                applied.append(e["id"])
            elif k == "reconciliation_rejected" and not any(p["plan_id"] == t["plan_id"] for p in cur.data["plans"]):
                cur = DocxRegistry(reject_plan(cur, t, decision_id=e["id"]))
                applied.append(e["id"])
            elif k == "document_accepted":
                doc = cur.document(t["doc_seq"])
                if doc is None:
                    raise DocxWorkspaceError(f"logged acceptance of unknown document {t['doc_seq']}; refusing")
                if doc["accepted_by_decision"] != e["id"] and doc["status"] != "accepted":
                    data = copy.deepcopy(cur.data)
                    data["documents"][t["doc_seq"] - 1].update(status="accepted", accepted_by_decision=e["id"])
                    cur = DocxRegistry(data)
                    applied.append(e["id"])
            elif k == "census_baseline_set" and e is last_census:
                cb = cur.data.get("census_baseline")
                if cb is None or cb["set_by_decision"] != e["id"]:
                    cur = DocxRegistry(self._with_baseline(cur, t, e["id"]))
                    applied.append(e["id"])
            elif k in ("chain_decided", "chain_deferred"):
                ch = next((c for c in cur.data["chains"] if c["chain_id"] == t.get("chain_id")), None)
                if ch is None:
                    raise DocxIntegrityError("E-38", f"logged {k} names key chain {t.get('chain_id')}, which the "
                                                     "registry state established by the earlier lines does not hold")
                if ch["decision"] != e["id"]:
                    # E (§6.3): the chain record created by the earlier plan line plus this line's target
                    reserved = reserved_ids(cur.data, lines[:i], self._attestations)
                    check_chain_line(cur.data, k, t, reserved=reserved if k == "chain_decided" else None,
                                     state_now=chain_state_sha256(cur.data["entries"], cur.data["keys"],
                                                                  ch["involved"], ch["key_set"]))
                    dec = t["decisions"] if k == "chain_decided" else {pid: {"decision": "defer"}
                                                                        for pid in ch["proposals"]}
                    data, _ = decide_chain(cur, t["chain_id"], dec, decision_id=e["id"], run_id=e["run_id"],
                                           now=e["at"], assigned_ids=t.get("assigned_ids"), reserved=reserved)
                    cur = DocxRegistry(data)
                    applied.append(e["id"])
            elif k in IDENTITY_KINDS and "proposal_id" in t and "chain_id" not in t and \
                    last_by_proposal.get(t["proposal_id"]) is e:
                p = next((x for x in cur.data["proposals"] if x["proposal_id"] == t["proposal_id"]), None)
                if p is None:
                    raise DocxWorkspaceError(f"logged decision on unknown proposal {t['proposal_id']}; refusing")
                if p.get("decision") != e["id"]:
                    dec = {"identity_same_item": "same_item", "identity_different_item": "different_item",
                           "identity_deferred": "defer"}[k]
                    data, _ = decide_proposal(cur, t["proposal_id"], dec, decision_id=e["id"], run_id=e["run_id"],
                                              now=e["at"], entry_id=t.get("entry_id"),
                                              option_identity=t.get("option_identity"), new_ids=t.get("new_ids"))
                    cur = DocxRegistry(data)
                    applied.append(e["id"])
        if len(lines) > start:
            n, tip = _log_state(raw_log)
            data = copy.deepcopy(cur.data)
            data["log_checkpoint"] = {"lines": n, "tip_sha256": tip}
            cur = DocxRegistry(data)
            self.recovered = applied
            self._backup(reg.to_bytes() if self.registry_file.exists() else None)
            _write_atomic(self.registry_file, cur.to_bytes())
        return cur

    @staticmethod
    def _check_census(reg: DocxRegistry, lines: list[dict]) -> None:
        """CB-7: a present baseline must agree with the log; absent = L1/L2 unavailable (not an error)."""
        cb = reg.data.get("census_baseline")
        logged = [e for e in lines if e["decision"] == "census_baseline_set"]
        if cb is None:
            if logged:
                raise DocxWorkspaceError("the log sets a census baseline the registry does not hold (CB-7)")
            return
        if not logged or logged[-1]["id"] != cb["set_by_decision"] or \
                logged[-1]["target"]["baseline_sha256"] != cb["baseline_sha256"]:
            raise DocxWorkspaceError("census baseline does not agree with the decision log (damaged, CB-7)")

    @staticmethod
    def _with_baseline(reg: DocxRegistry, t: dict, decision_id: str) -> dict:
        data = copy.deepcopy(reg.data)
        doc = reg.document(t["doc_seq"])
        data["census_baseline"] = {"doc_seq": t["doc_seq"], "document_fingerprint": doc["document_fingerprint"],
                                   "normalization": doc["normalization"], "census": t["census"],
                                   "baseline_sha256": t["baseline_sha256"], "set_by_decision": decision_id}
        return data

    # -------------------------------------------------------------- commit (§7.2)
    def _backup(self, registry_bytes: bytes | None) -> Path:
        log = self.log_file.read_bytes() if self.log_file.exists() else b""
        tip = _sha_bytes(log.split(b"\n")[-2]) if log else GENESIS
        base = f"{_sha_bytes(registry_bytes or b'')[:16]}-{tip[:16]}"
        root = self.root / "backups" / self.source_id
        files = {"id_registry.json": registry_bytes, "decisions.jsonl": log or None,
                 "attestations.jsonl": self.attestation_file.read_bytes() if self.attestation_file.exists() else None}
        manifest = {"format": "teps-docx-backup/1", "files": {n: _sha_bytes(b) for n, b in files.items() if b}}
        body = canonical_json(manifest) + b"\n"
        n = 0
        while True:
            snap = root / (base if n == 0 else f"{base}-{n}")
            m = snap / "manifest.json"
            if m.exists() and m.read_bytes() == body:
                return snap                                              # identical complete snapshot: reused
            if not snap.exists():
                break
            n += 1                                                       # an incomplete one is never used
        for name, b in files.items():
            if b:
                _write_once(snap / name, b)
        _write_once(snap / "manifest.json", body)
        return snap

    def _commit(self, lines: list[dict], new_data: dict | None) -> list[dict]:
        """§7.2 for every append (DL-8): step 0 verify -> 1 backup -> 2 log -> 3 registry with the checkpoint
        advanced. `new_data` None = the action has no registry effect except the checkpoint."""
        if not lines and new_data is None:
            return []
        data = copy.deepcopy(new_data if new_data is not None else self.registry.data)
        DocxRegistry(data)                                                              # step 0: validate first
        state = _log_state(self.log_file.read_bytes() if self.log_file.exists() else b"")
        cp = self.registry.data["log_checkpoint"]
        if (cp["lines"], cp["tip_sha256"]) != state:
            raise DocxWorkspaceError("the decision log is not at the registry checkpoint (changed since the "
                                     "workspace was opened?); nothing written (DL-8)")
        self._backup(self.registry.to_bytes() if self.registry_file.exists() else None)  # step 1
        _fault("after_backup")
        written = append_docx_log(self.log_file, lines) if lines else []               # step 2
        _fault("after_log")
        if written:
            n, tip = _log_state(self.log_file.read_bytes())
            data["log_checkpoint"] = {"lines": n, "tip_sha256": tip}
        new_reg = DocxRegistry(data)                                                    # step 3
        raw = new_reg.to_bytes()
        _fault("before_registry")
        _write_atomic(self.registry_file, raw)
        self.registry = new_reg
        self.lines = read_docx_log(self.log_file)
        return written

    # -------------------------------------------------------------- plans (§5, §7.1)
    def compute_plan(self, run_document: dict, *, ranker=None) -> dict:
        self._check_open()
        scan_duplicate_sources(self.root, self.source_id, run_document.get("source_sha256", ""),
                               run_document.get("document_fingerprint", ""))                  # RV-07 / E-01
        return compute_plan(self.registry, run_document, ranker=ranker)

    def apply_automatic(self, plan: dict, *, at: str | None = None) -> None:
        """A plan whose items are all L0/L1/L2 (and nothing missing) is applied without a decision line. A plan with
        supersession targets is refused (E-36)."""
        self._check_open()
        try:
            data = apply_plan(self.registry, plan, decision_id=None, assigned={}, run_id=self.run_id,
                              now=at or _now(), automatic_only=True)
        except DocxIntegrityError as x:
            raise DocxWorkspaceError(f"{x.code}: {x}")
        self._commit([], data)

    def _reserved(self) -> set[str]:
        return reserved_ids(self.registry.data, self.lines, self._attestations)

    # -------------------------------------------------------------- one-time confirmation challenge (§7.4.2)
    def issue_challenge(self, plan: dict) -> dict:
        """Step 2: after the CLI displayed the whole target list. Runs the A6 checks on the plan (E-38 / E-14), then
        creates a challenge bound to source_id, plan_sha256, supersedes_sha256, supersedes_count and
        registry_sha256, valid for 10 minutes on a monotonic clock, kept only in this workspace's memory. A new
        challenge for the same plan invalidates the previous one. Refused without an interactive terminal (E-38).
        Returns {challenge_id, phrase, expires_in_s} for the CLI to show."""
        self._check_open()
        if not _interactive_terminal():
            raise DocxWorkspaceError("E-38: a confirmation challenge is issued only to an interactive terminal; "
                                     "non-interactive confirmation of a plan with supersession targets is refused")
        try:
            verify_plan(plan)
        except DocxIntegrityError as x:
            raise DocxWorkspaceError(f"{x.code}: {x}")
        if not plan_has_targets(plan):
            raise DocxWorkspaceError("this plan has no supersession targets; it needs no challenge")
        if plan["registry_sha256"] != self.registry.sha256():
            raise DocxWorkspaceError("E-14: plan was computed on another registry state; recompute it")
        for rec in self._challenges.values():
            if rec["plan_sha256"] == plan["plan_sha256"] and rec["state"] == "issued":
                rec["state"] = "invalidated"
        cid = random_id("dec", set(self._challenges)).replace("dec_", "chl_", 1)
        rec = {"challenge_id": cid, "source_id": self.source_id, "plan_sha256": plan["plan_sha256"],
               "supersedes_sha256": plan["supersedes_sha256"], "supersedes_count": plan["supersedes_count"],
               "registry_sha256": plan["registry_sha256"], "expires_at": _monotonic() + CHALLENGE_TTL_S,
               "phrase": confirmation_phrase(plan["supersedes_count"], plan["plan_sha256"]), "state": "issued"}
        self._challenges[cid] = rec
        return {"challenge_id": cid, "phrase": rec["phrase"], "expires_in_s": CHALLENGE_TTL_S}

    def challenge_expired(self, challenge_id: str) -> bool:
        rec = self._challenges.get(challenge_id)
        return rec is None or rec["state"] != "issued" or _monotonic() > rec["expires_at"]

    def _consume_challenge(self, challenge) -> dict:
        """Step 5.1: the challenge exists here, is unused and not expired; it is marked used now, so it is spent
        whatever the outcome of the following checks."""
        if not isinstance(challenge, (tuple, list)) or len(challenge) != 2:
            raise DocxWorkspaceError("E-38: a challenge is (challenge_id, typed phrase)")
        rec = self._challenges.get(challenge[0]) if isinstance(challenge[0], str) else None
        if rec is None:
            raise DocxWorkspaceError("E-38: unknown challenge (not issued by this open workspace)")
        state = rec["state"]
        rec["state"] = "used"
        if state != "issued":
            raise DocxWorkspaceError(f"E-38: the challenge was already {state}; obtain a new one")
        if _monotonic() > rec["expires_at"]:
            raise DocxWorkspaceError("E-38: the challenge expired; re-display the plan and obtain a new one")
        return rec

    def confirm_plan(self, plan: dict, *, actor: str, at: str | None = None, challenge=None,
                     interactive=None) -> list[dict]:
        """RV-09: the plan as a whole. Writes reconciliation_confirmed (with the full plan and the new IDs, so a
        replay is exact) and one identity_same_item line per bulk-matched item; confirming applies the plan's
        supersession in the same action (D-1).

        Order (spec rev. 3.2 §7.4.2 step 5, §7.2 step 0): consume the challenge if one is given; A6 on the plan
        (E-38); phrase and bound values (E-38); a decided plan is a no-op (DL-7); a plan with targets needs a valid
        challenge and an interactive terminal (E-38) — `interactive` is never trusted and has no effect; the registry
        is the plan's (E-14); supersedes and assigned_ids (E-38)."""
        self._check_open()
        _require_user(actor)
        at = at or _now()
        rec = self._consume_challenge(challenge) if challenge is not None else None
        try:
            verify_plan(plan)
        except DocxIntegrityError as x:
            raise DocxWorkspaceError(f"{x.code}: {x}")
        if rec is not None:
            if challenge[1] != rec["phrase"]:
                raise DocxWorkspaceError("E-38: the typed phrase is not the confirmation phrase")
            bound = {k: rec[k] for k in ("source_id", "plan_sha256", "supersedes_sha256", "supersedes_count",
                                         "registry_sha256")}
            now_vals = {"source_id": self.source_id, "plan_sha256": plan["plan_sha256"],
                        "supersedes_sha256": supersedes_values(plan["supersedes"])[0],
                        "supersedes_count": supersedes_values(plan["supersedes"])[1],
                        "registry_sha256": plan["registry_sha256"]}
            if bound != now_vals:
                raise DocxWorkspaceError("E-38: the challenge is bound to another plan, target list, registry state "
                                         "or source")
        if any(p["plan_id"] == plan["plan_id"] for p in self.registry.data["plans"]):
            return []                                                                    # DL-7: no-op
        if plan_has_targets(plan):
            if rec is None:
                raise DocxWorkspaceError("E-38: a plan with supersession targets is confirmed only with a valid "
                                         "one-time challenge (an interactive flag never replaces it)")
            if not _interactive_terminal():
                raise DocxWorkspaceError("E-38: non-interactive confirmation of a plan with supersession targets is "
                                         "refused")
        if plan["registry_sha256"] != self.registry.sha256():
            raise DocxWorkspaceError("plan was computed on another registry state (superseded, E-14)")
        reserved = self._reserved()
        assigned = assign_ids(self.registry, plan, reserved)
        taken = {e["id"] for e in self.lines}
        target = {"plan_id": plan["plan_id"], "plan_sha256": plan["plan_sha256"],
                  "registry_sha256": plan["registry_sha256"], "plan": plan, "assigned_ids": assigned}
        try:
            verify_confirmed_target(target)
            check_assigned(assigned, required_for_plan(plan), reserved)
            conf = document_line("reconciliation_confirmed", actor=actor, at=at, run_id=self.run_id,
                                 taken_ids=taken, target=target)
            data = apply_plan(self.registry, plan, decision_id=conf["id"], assigned=assigned, run_id=self.run_id,
                              now=at, reserved=reserved)
        except DocxIntegrityError as x:
            raise DocxWorkspaceError(f"{x.code}: {x}")
        lines = [conf]
        for it in plan["items"]:
            if it["level"] in ("L3", "L4"):
                c = it["candidate"]
                e = make_entry(decision="identity_same_item", actor=actor, at=at, run_id=self.run_id,
                               item_key=c["item_key"], record=_record(c["kind"]),
                               target={"plan_id": plan["plan_id"], "plan_sha256": plan["plan_sha256"]},
                               taken_ids=taken | {conf["id"]})
                lines.append(line_from_entry(e, it["item_id"]))
        self._dl3_registry(lines[1:], data)
        return self._commit(lines, data)

    def reject_plan(self, plan: dict, *, actor: str, at: str | None = None) -> list[dict]:
        self._check_open()
        _require_user(actor)
        if any(p["plan_id"] == plan["plan_id"] for p in self.registry.data["plans"]):
            return []
        line = document_line("reconciliation_rejected", actor=actor, at=at or _now(), run_id=self.run_id,
                             target={"plan_id": plan["plan_id"], "plan_sha256": plan["plan_sha256"],
                                     "registry_sha256": plan["registry_sha256"], "doc_seq": plan["doc_seq"]},
                             taken_ids={e["id"] for e in self.lines})
        return self._commit([line], reject_plan(self.registry, plan, decision_id=line["id"]))

    def decide(self, proposal_id: str, decision: str, *, actor: str, entry_id: str | None = None,
               option_identity: str | None = None, at: str | None = None) -> list[dict]:
        """An individual (L5) identity decision; option identity (O-3) is part of it."""
        self._check_open()
        _require_user(actor)
        at = at or _now()
        p = next((x for x in self.registry.data["proposals"] if x["proposal_id"] == proposal_id), None)
        if p is None:
            raise DocxWorkspaceError(f"no proposal {proposal_id}")
        if p["status"] == "superseded":
            raise DocxWorkspaceError(f"E-37: proposal {proposal_id} was superseded by plan {p.get('superseded_by')}; "
                                     "decide in that plan")
        if p.get("chain_id"):
            raise DocxWorkspaceError(f"proposal {proposal_id} belongs to key chain {p['chain_id']}: decide the whole "
                                     "chain (decide_chain); members are never decided individually (E-32)")
        taken = set()
        c = p["candidate"]
        reserved = self._reserved()
        new_ids = {"item_id": self.registry.new_id("rdp" if c["kind"] == "reading_passage" else "rdq", taken,
                                                   reserved),
                   "option_ids": [self.registry.new_id("opt", taken, reserved) for _ in c.get("options", [])]}
        kind = {"same_item": "identity_same_item", "different_item": "identity_different_item",
                "defer": "identity_deferred"}.get(decision)
        if kind is None:
            raise DocxWorkspaceError(f"unknown decision {decision!r}")
        target = {"proposal_id": proposal_id, "entry_id": entry_id, "option_identity": option_identity,
                  "new_ids": new_ids}
        ids_taken = {e["id"] for e in self.lines}
        probe = make_entry(decision=kind, actor=actor, at=at, run_id=self.run_id, item_key=c["item_key"],
                           record=_record(c["kind"]), target=target, taken_ids=ids_taken)
        data, facts = decide_proposal(self.registry, proposal_id, decision, decision_id=probe["id"],
                                      run_id=self.run_id, now=at, entry_id=entry_id,
                                      option_identity=option_identity, new_ids=new_ids)
        iid = facts["item_id"]
        probe["item_key"] = data["entries"][iid]["item_key"] or data["entries"][iid]["key_history"][-1]["item_key"]
        lines = [line_from_entry(probe, iid)]
        if facts.get("option_line"):
            e = make_entry(decision=facts["option_line"], actor=actor, at=at, run_id=self.run_id,
                           item_key=probe["item_key"], record="question",
                           target={"proposal_id": proposal_id}, taken_ids=ids_taken | {probe["id"]})
            lines.append(line_from_entry(e, iid))
        if decision != "defer":
            self._dl3_registry(lines, data)
        return self._commit(lines, data)

    # -------------------------------------------------------------- key chains (RISK_REMEDIATION §3)
    def _normalize_chain_decisions(self, ch: dict, decisions: dict) -> dict:
        """Every proposal of the chain gets an entry. Roots need an explicit decision; a demoted member defaults to
        its original exact match (or a new item when it had none). Unknown proposal IDs are refused."""
        props = {p["proposal_id"]: p for p in self.registry.data["proposals"] if p["proposal_id"] in ch["proposals"]}
        unknown = set(decisions) - set(props)
        if unknown:
            raise DocxWorkspaceError(f"proposals {sorted(unknown)} are not in key chain {ch['chain_id']} (E-38)")
        out = {}
        for pid, p in sorted(props.items()):
            d = decisions.get(pid)
            if d is None:
                if p["reason"] != "key_held":
                    raise DocxWorkspaceError(f"root {pid} ({p['reason']}) needs an explicit user decision")
                df = p.get("demoted_from") or {}
                d = {"decision": "same_item", "entry_id": df["item_id"]} if df.get("item_id") else \
                    {"decision": "different_item"}
            out[pid] = {"decision": d.get("decision"), "entry_id": d.get("entry_id"),
                        "option_identity": d.get("option_identity")}
        return out

    def decide_chain(self, chain_id: str, decisions: dict, *, actor: str, at: str | None = None) -> list[dict]:
        """§3.4-§3.8: decide (or, with any `defer`, defer) a whole key chain in one action: one `chain_decided` (or
        `chain_deferred`) line plus one identity line per decided proposal (DL-2) and the O-3 option lines, written
        backup -> log -> registry. Repeating a recorded decision is a no-op (DL-7); a different one is refused."""
        self._check_open()
        _require_user(actor)
        at = at or _now()
        ch = next((c for c in self.registry.data["chains"] if c["chain_id"] == chain_id), None)
        if ch is None:
            raise DocxWorkspaceError(f"no key chain {chain_id}")
        if ch["status"] == "superseded":
            raise DocxWorkspaceError(f"E-37: key chain {chain_id} was superseded by plan {ch.get('superseded_by')}; "
                                     "decide in that plan")
        norm = self._normalize_chain_decisions(ch, decisions)
        defer = sorted(pid for pid, d in norm.items() if d["decision"] == "defer")
        if ch["status"] == "decided":
            if not defer and ch["decisions"] == norm:
                return []                                                                    # DL-7
            raise DocxWorkspaceError(f"key chain {chain_id} is already decided differently")
        taken = {e["id"] for e in self.lines}
        if defer:
            if ch["status"] == "deferred":
                return []                                                                    # DL-7
            line = document_line("chain_deferred", actor=actor, at=at, run_id=self.run_id, taken_ids=taken,
                                 target={"chain_id": chain_id, "state_sha256": ch["state_sha256"],
                                         "deferred_by": defer[0]})
            try:
                check_chain_line(self.registry.data, "chain_deferred", line["target"], reserved=None,
                                 state_now=self._chain_state(ch))
                data, _ = decide_chain(self.registry, chain_id, {pid: {"decision": "defer"} for pid in norm},
                                       decision_id=line["id"], run_id=self.run_id, now=at)
            except DocxRegistryError as x:
                raise DocxWorkspaceError(f"key chain not deferred: {x}")
            return self._commit([line], data)
        new_taken: set[str] = set()
        reserved = self._reserved()
        props = {p["proposal_id"]: p for p in self.registry.data["proposals"] if p["proposal_id"] in norm}
        assigned = {pid: {"item_id": self.registry.new_id("rdp" if props[pid]["candidate"]["kind"] == "reading_passage"
                                                          else "rdq", new_taken, reserved),
                          "option_ids": [self.registry.new_id("opt", new_taken, reserved)
                                         for _ in props[pid]["candidate"].get("options", [])]} for pid in sorted(norm)}
        line = document_line("chain_decided", actor=actor, at=at, run_id=self.run_id, taken_ids=taken,
                             target={"chain_id": chain_id, "plan_id": ch["plan_id"],
                                     "state_sha256": ch["state_sha256"], "decisions": norm, "assigned_ids": assigned})
        try:
            check_chain_line(self.registry.data, "chain_decided", line["target"], reserved=reserved,
                             state_now=self._chain_state(ch))                       # E items 1-6 before writing
            data, facts = decide_chain(self.registry, chain_id, norm, decision_id=line["id"], run_id=self.run_id,
                                       now=at, assigned_ids=assigned, reserved=reserved)
            DocxRegistry(data)
        except DocxRegistryError as x:
            raise DocxWorkspaceError(f"key chain not decided, nothing written: {x}")
        lines = [line]
        ids = taken | {line["id"]}
        for f in facts:
            c = props[f["proposal_id"]]["candidate"]
            key = data["entries"][f["item_id"]]["item_key"]
            e = make_entry(decision=f["kind"], actor=actor, at=at, run_id=self.run_id, item_key=key,
                           record=_record(c["kind"]), target={"chain_id": chain_id, "proposal_id": f["proposal_id"]},
                           taken_ids=ids)
            ids.add(e["id"])
            lines.append(line_from_entry(e, f["item_id"]))
            if f.get("option_line"):
                o = make_entry(decision=f["option_line"], actor=actor, at=at, run_id=self.run_id, item_key=key,
                               record="question", target={"chain_id": chain_id, "proposal_id": f["proposal_id"]},
                               taken_ids=ids)
                ids.add(o["id"])
                lines.append(line_from_entry(o, f["item_id"]))
        self._dl3_registry(lines[1:], data)
        return self._commit(lines, data)

    def _chain_state(self, ch: dict) -> str:
        d = self.registry.data
        return chain_state_sha256(d["entries"], d["keys"], ch["involved"], ch["key_set"])

    # -------------------------------------------------------------- documents and census (CB-3, CB-6)
    def accept_document(self, doc_seq: int, *, actor: str, at: str | None = None) -> list[dict]:
        self._check_open()
        _require_user(actor)
        doc = self.registry.document(doc_seq)
        if doc is None:
            raise DocxWorkspaceError(f"no document {doc_seq}")
        if doc["status"] == "accepted":
            return []                                                                        # DL-7
        if not any(p["doc_seq"] == doc_seq and p["status"] == "confirmed" for p in self.registry.data["plans"]):
            raise DocxWorkspaceError("a document is accepted only after its plan was confirmed")
        line = document_line("document_accepted", actor=actor, at=at or _now(), run_id=self.run_id,
                             target={"doc_seq": doc_seq, "source_sha256": doc["source_sha256"],
                                     "document_fingerprint": doc["document_fingerprint"]},
                             taken_ids={e["id"] for e in self.lines})
        data = copy.deepcopy(self.registry.data)
        data["documents"][doc_seq - 1].update(status="accepted", accepted_by_decision=line["id"])
        return self._commit([line], data)

    def set_census_baseline(self, doc_seq: int, census: dict, *, actor: str, replace: bool = False,
                            at: str | None = None) -> list[dict]:
        """CB-3 (first baseline) and CB-6 (a replacement needs replace=True and no open census-warning
        proposal). Never called automatically."""
        self._check_open()
        _require_user(actor)
        doc = self.registry.document(doc_seq)
        if doc is None or doc["status"] != "accepted":
            raise DocxWorkspaceError("a census baseline needs an accepted document")
        cur = self.registry.data.get("census_baseline")
        sha = census_sha256(census)
        if cur is not None and cur["baseline_sha256"] == sha and cur["doc_seq"] == doc_seq:
            return []                                                                        # DL-7
        if cur is not None and not replace:
            raise DocxWorkspaceError("a census baseline exists; replacing it needs an explicit decision (CB-6)")
        if any(p["reason"] == "census_warning" and p["status"] in ("open", "deferred")
               for p in self.registry.data["proposals"]):
            raise DocxWorkspaceError("unresolved census warnings: the baseline is not changed (CB-6)")
        line = document_line("census_baseline_set", actor=actor, at=at or _now(), run_id=self.run_id,
                             target={"doc_seq": doc_seq, "baseline_sha256": sha, "census": census},
                             taken_ids={e["id"] for e in self.lines})
        return self._commit([line], self._with_baseline(self.registry, line["target"], line["id"]))

    # -------------------------------------------------------------- staging records (WS-3)
    def _dl3_record(self, record: dict) -> tuple[str, dict]:
        """DL-3 (3)(4) and the key check (2) for a staging record."""
        ing = record.get("ingest") or {}
        if record.get("schema_version") != "2.3" or ing.get("source_kind") != "docx":
            raise DocxWorkspaceError("only Schema 2.3 DOCX records belong to a DOCX workspace")
        fp = (ing.get("source_ref") or {}).get("document_fingerprint")
        if not any(d["document_fingerprint"] == fp for d in self.registry.data["documents"]):
            raise DocxWorkspaceError("the record's document_fingerprint is not a registry document (DL-3)")
        iid = _item_id(record)
        e = self.registry.entry(iid)
        if e is None:
            raise DocxWorkspaceError(f"item {iid!r} is not in the registry (DL-3, E-20)")
        if e["item_key"] != ing.get("item_key"):
            raise DocxWorkspaceError("the record's item_key is not the entry's current key (DL-3)")
        return iid, e

    def _dl3_registry(self, lines: list[dict], data: dict) -> None:
        for line in lines:
            e = data["entries"].get(line["item_id"])
            if e is None:
                raise DocxWorkspaceError(f"decision for unknown item {line['item_id']} (DL-3)")
            if e["item_key"] != line["item_key"]:
                raise DocxWorkspaceError("decision line key is not the entry's current key (DL-3)")

    def write_staging_record(self, record: dict, doc_seq: int, passage: dict | None = None) -> Path:
        self._check_open()
        iid, _ = self._dl3_record(record)
        errs = validate(record, passages={passage["passage_id"]: passage} if passage else None)
        if errs:
            raise DocxWorkspaceError("staging record is not valid: " + "; ".join(errs))
        doc = self.registry.document(doc_seq)
        if doc is None or doc["document_fingerprint"] != record["ingest"]["source_ref"]["document_fingerprint"]:
            raise DocxWorkspaceError("the record does not belong to that document")
        path = self.staging_path(doc_seq, iid)
        _write_once(path, canonical_json(record) + b"\n")
        return path

    # -------------------------------------------------------------- item decisions (WS-4, DL-3, DL-7)
    def record_decision(self, fn, record: dict, passage: dict | None = None, *, actor: str,
                        at: str | None = None, note: str | None = None) -> tuple[dict, dict | None]:
        """`fn` is one of the existing pure functions (approve_content, reject_content, verify_answer,
        reject_answer). Returns (record, written line) or (record, None) for a no-op."""
        self._check_open()
        iid, _ = self._dl3_record(record)
        rec, e = fn(record, passage, actor=actor, at=at, run_id=self.run_id, note=note)
        line = line_from_entry(e, iid)
        ch, ah = line["content_sha256"], line["answer_sha256"]
        if ch is not None and ch != content_sha256(rec["item"]):
            raise DocxWorkspaceError("decision hash is not the record's projection (DL-3)")
        if ah is not None and ah != answer_sha256(rec["item"], passage):
            raise DocxWorkspaceError("decision hash is not the record's projection (DL-3)")
        if is_noop(self.lines, line):
            return record, None
        return rec, self._commit([line], None)[0]

    def carry_over(self, record: dict, passage: dict | None = None) -> dict:
        self._check_open()
        self._dl3_record(record)
        rec, lines = carry_over_docx(record, self.lines, passage, run_id=self.run_id)
        if lines:
            self._commit(lines, None)
        return rec

    # -------------------------------------------------------------- attestations (WS-7)
    def record_attestation(self, attestation: dict, sheet: list[dict]) -> bool:
        self._check_open()
        scope = attestation.get("scope") or {}
        if scope.get("source_id") != self.source_id:
            raise DocxWorkspaceError("the attestation's scope.source_id is not this source")
        if not any(d["status"] == "accepted" and d["document_fingerprint"] == scope.get("document_fingerprint")
                   for d in self.registry.data["documents"]):
            raise DocxWorkspaceError("the attestation must name an accepted document")
        for row in sheet:
            e = self.registry.entry(row.get("question_id"))
            if e is None or e["kind"] != "reading_question":
                raise DocxWorkspaceError("every sheet question must be a registry entry")
        errs = attestation_problems(attestation, sheet)
        if errs:
            raise DocxWorkspaceError("; ".join(errs))
        try:
            written = append_attestation(self.attestation_file, attestation)
        except AttestationError as x:
            raise DocxWorkspaceError(str(x))
        self._attestations = read_attestations(self.attestation_file)
        return written


def _record(kind: str) -> str:
    return "passage" if kind == "reading_passage" else "question"


# ------------------------------------------------------------------ rollback preservation (§9, RV-06)

ARTIFACT_FORMAT_DOCX = "teps-s4-rollback-artifacts-docx/1"


def _archive_log_check(ws: DocxWorkspace) -> None:
    """The DOCX reader, plus DL-8: the registry file's checkpoint must name a prefix of the log file."""
    read_docx_log(ws.log_file)
    reg = DocxRegistry.from_bytes(ws.registry_file.read_bytes(), ws.source_id)
    problem = checkpoint_problem(reg.data["log_checkpoint"], ws.log_file.read_bytes())
    if problem:
        raise DocxWorkspaceError(problem)


def archive_docx_source_artifacts(ws: DocxWorkspace, archive_dir) -> Path:
    """Copy-only, write-once preservation of a DOCX source. Each artifact is validated by its own format: the
    registry by the DOCX v2 checker, the log by the DOCX reader, the attestations by their reader, the census
    baseline by its hash. Never changes the data root. Returns the manifest path."""
    ws._check_open()
    base = Path(archive_dir) / "artifacts" / ws.source_id
    items = []
    for kind, path, check in (
            ("registry", ws.registry_file, lambda: DocxRegistry.from_bytes(ws.registry_file.read_bytes(),
                                                                           ws.source_id)),
            ("decision_log", ws.log_file, lambda: _archive_log_check(ws)),
            ("attestations", ws.attestation_file, lambda: read_attestations(ws.attestation_file))):
        rel = path.relative_to(ws.root).as_posix()
        if not path.exists():
            items.append({"kind": kind, "path": rel, "present": False})
            continue
        raw = path.read_bytes()
        try:
            check()
            problem = None
        except Exception as x:
            problem = f"{type(x).__name__}: {x}"
        sha = _sha_bytes(raw)
        name = f"{kind}-{sha}{path.suffix}"
        _write_once(base / name, raw)
        items.append({"kind": kind, "path": rel, "present": True, "file": name, "sha256": sha, "bytes": len(raw),
                      "verified": problem is None, "problem": problem})
    cb = ws.registry.data.get("census_baseline")
    evidence = None if cb is None else {"baseline_sha256": cb["baseline_sha256"],
                                        "verified": census_sha256(cb["census"]) == cb["baseline_sha256"]}
    manifest = {"archive_format": ARTIFACT_FORMAT_DOCX, "source_id": ws.source_id, "registry_schema":
                ws.registry.data["schema"], "artifacts": items, "census_baseline": evidence}
    body = canonical_json(manifest)
    mpath = base / f"manifest-{_sha_bytes(body)}.json"
    _write_once(mpath, body + b"\n")
    return mpath
