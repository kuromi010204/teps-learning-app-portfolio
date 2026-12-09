"""DOCX identity registry, schema `teps-s4-id-registry-docx/2` (REGISTRY_V2_FINAL_SPEC.md rev. 2, §2-§5, §8).

Used only by DOCX sources (decision M2). The OCR registry (`pipeline.s4_registry`, `teps-s4-id-registry/1`) is not
changed and cannot read this document (different `schema`), and this module refuses OCR keys.

This module is pure: it validates and transforms an in-memory registry document. Locking, backups, the decision log
and file writes are done by `pipeline.docx_workspace.DocxWorkspace`.

Main rules:
- primary key = item ID (`rdp_…` / `rdq_…`, random, never reused); `keys` maps each active present entry's current
  `item_key` to its ID (a bijection); history in `key_history`; no aliases (RV-02);
- DOCX key grammar `k2|rp|<src>|gNNN`, `k2|rq|<src>|gNNN|qNN`, `k2|dr|<src>|gNNN|dNN` (RV-05);
- an option ID is bound to one `text_fp` for its lifetime (O-5);
- the census baseline lives inside the registry with its own SHA-256 (CB-1, CB-2);
- `log_checkpoint` (DL-8, REGISTRY_V2_RISK_REMEDIATION.md §1.4) is required: the line count and tip SHA-256 of the
  DOCX decision log when the registry was written. Its agreement with the log is checked by the workspace.
- `chains` (REGISTRY_V2_RISK_REMEDIATION.md §3): key chains created by plan confirmation. A proposal with a
  `chain_id` is decided or deferred only together with its whole chain.
- supersession (D-1, D-3; spec rev. 3.2 §2 invariant 8, remediation §10.6): proposals and chains may be `superseded`
  by a later confirmed plan; such a record names the `reconciliation_confirmed` decision and the plan, and that plan's
  recorded `supersedes` lists it. `decided` and `superseded` are terminal.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from pathlib import Path
from typing import Iterable

from contracts.hashes import canonical_json
from pipeline.s4_registry import RANDOM_ID, SHA256, RegistryError, random_id, validate_source_id

__all__ = [
    "DOCX_KIND_CODE", "DOCX_LOCATORS", "DocxRegistry", "DocxRegistryError", "ID_FIELD", "NORMALIZATION",
    "REGISTRY_SCHEMA_DOCX", "census_differences", "census_sha256", "check_docx_registry", "docx_registry_path",
    "make_docx_key", "parse_docx_key", "registry_sha256", "scan_duplicate_sources", "validate_docx_source_id",
]

REGISTRY_SCHEMA_DOCX = "teps-s4-id-registry-docx/2"
NORMALIZATION = "docnorm/1"
DOCX_KIND_CODE = {"reading_passage": "rp", "reading_question": "rq"}
ID_PREFIX = {"reading_passage": "rdp", "reading_question": "rdq"}
ID_FIELD = {"reading_passage": "passage_id", "reading_question": "question_id"}
DOCX_LOCATORS = {
    "rp": re.compile(r"^g\d{3,}$"),
    "rq": re.compile(r"^g\d{3,}\|q\d{2,}$"),
    "dr": re.compile(r"^g\d{3,}\|d\d{2,}$"),
}
DEC_ID = re.compile(r"^dec_[0-9A-HJKMNP-TV-Z]{26}$")
DOC_STATUS = ("observed", "accepted", "rejected")
PLAN_STATUS = ("confirmed", "rejected")
CHAIN_STATUS = ("open", "deferred", "decided", "superseded")
PROPOSAL_STATUS = ("open", "deferred", "decided", "superseded")
GENESIS = "0" * 64


class DocxRegistryError(RegistryError):
    """A DOCX registry document or a requested change violates a Registry v2 rule (fail-closed)."""


# ------------------------------------------------------------------ source ids and keys

def validate_docx_source_id(source_id: str, *, ocr_source_ids: Iterable[str] = ()) -> str:
    """D-04: a user-assigned value (this module never generates one). Must match the source-id grammar and must
    not be the ID of an OCR source."""
    try:
        validate_source_id(source_id)
    except RegistryError as x:
        raise DocxRegistryError(str(x))
    if source_id in set(ocr_source_ids):
        raise DocxRegistryError(f"source_id {source_id!r} is already an OCR source")
    return source_id


def parse_docx_key(key: str) -> tuple[str, str, str]:
    """(kind_code, source_id, locator) of a DOCX key; OCR and legacy keys are refused."""
    if not isinstance(key, str):
        raise DocxRegistryError(f"item_key must be a string, got {key!r}")
    parts = key.split("|", 3)
    if len(parts) != 4 or parts[0] != "k2" or parts[1] not in DOCX_LOCATORS:
        raise DocxRegistryError(f"not a DOCX item_key {key!r} (expected k2|rp/rq/dr|source_id|g…)")
    try:
        validate_source_id(parts[2])
    except RegistryError as x:
        raise DocxRegistryError(str(x))
    if not DOCX_LOCATORS[parts[1]].match(parts[3]):
        raise DocxRegistryError(f"malformed DOCX {parts[1]} locator {parts[3]!r} in {key!r}")
    return parts[1], parts[2], parts[3]


def make_docx_key(code: str, source_id: str, group: int, *, question: int | None = None,
                  draft: int | None = None) -> str:
    loc = f"g{group:03d}"
    if code == "rq":
        loc += f"|q{question:02d}"
    elif code == "dr":
        loc += f"|d{draft:02d}"
    key = f"k2|{code}|{source_id}|{loc}"
    parse_docx_key(key)
    return key


def group_of(key: str) -> int:
    return int(parse_docx_key(key)[2].split("|")[0][1:])


def docx_registry_path(root: str | Path, source_id: str) -> Path:
    return Path(root) / "ingest" / "s4" / validate_source_id(source_id) / "id_registry.json"


# ------------------------------------------------------------------ census (CB-2, CB-4)

def census_sha256(census: dict) -> str:
    return hashlib.sha256(canonical_json(census)).hexdigest()


def _flatten(obj, prefix=()) -> set:
    if isinstance(obj, dict):
        out = set()
        for k, v in obj.items():
            out |= _flatten(v, prefix + (str(k),))
        return out or {prefix + ("{}",)}
    if isinstance(obj, list):
        out = set()
        for v in obj:
            out |= _flatten(v, prefix)
        return out or {prefix + ("[]",)}
    return {prefix + (json.dumps(obj, sort_keys=True),)}


def census_differences(baseline: dict, census: dict) -> list[str]:
    """CB-4: every difference, in either direction. No property is classified as harmless or harmful."""
    a, b = _flatten(baseline), _flatten(census)
    return sorted(["added: " + "/".join(x) for x in b - a] + ["removed: " + "/".join(x) for x in a - b])


# ------------------------------------------------------------------ the document check

def registry_sha256(data: dict) -> str:
    return hashlib.sha256(canonical_json(data)).hexdigest()


def check_docx_registry(data: dict) -> list[str]:
    """All invariants of spec §2 (and design §4.3). For `log_checkpoint` only its form is checked here; whether it is a
    prefix of the log (invariant 5) needs the log and is checked by `DocxWorkspace` on open (E-28)."""
    errs: list[str] = []
    if not isinstance(data, dict):
        return ["registry is not an object"]
    if data.get("schema") != REGISTRY_SCHEMA_DOCX:
        errs.append(f"schema must be {REGISTRY_SCHEMA_DOCX!r}")
    src = data.get("source_id")
    try:
        validate_source_id(src)
    except RegistryError:
        errs.append("invalid source_id")
    if data.get("source_kind") != "docx":
        errs.append("source_kind must be 'docx'")
    need = {"documents": list, "entries": dict, "keys": dict, "proposals": list, "plans": list,
            "log_checkpoint": dict, "chains": list}
    for k, t in need.items():
        if not isinstance(data.get(k), t):
            return errs + [f"{k} must be a {t.__name__}"]
    extra = set(data) - set(need) - {"schema", "source_id", "source_kind", "census_baseline"}
    if extra:
        errs.append(f"unknown top-level fields {sorted(extra)}")
    cp = data["log_checkpoint"]
    if set(cp) != {"lines", "tip_sha256"} or not isinstance(cp.get("lines"), int) or isinstance(cp["lines"], bool) \
            or cp["lines"] < 0 or not isinstance(cp.get("tip_sha256"), str) or not SHA256.match(cp["tip_sha256"]):
        errs.append("log_checkpoint must be {lines: int >= 0, tip_sha256: sha256} (DL-8)")
    # documents
    docs = data["documents"]
    seen_sha, seen_fp = set(), set()
    for n, d in enumerate(docs, start=1):
        if not isinstance(d, dict) or d.get("doc_seq") != n:
            errs.append(f"documents[{n - 1}]: doc_seq must be {n}")
            continue
        if not isinstance(d.get("source_sha256"), str) or not SHA256.match(d["source_sha256"]):
            errs.append(f"document {n}: invalid source_sha256")
        if d.get("source_sha256") in seen_sha:
            errs.append(f"document {n}: source_sha256 recorded twice")
        seen_sha.add(d.get("source_sha256"))
        pair = (d.get("normalization"), d.get("document_fingerprint"))
        if d.get("normalization") != NORMALIZATION or not isinstance(pair[1], str) or not SHA256.match(pair[1]):
            errs.append(f"document {n}: normalization must be {NORMALIZATION} with a document_fingerprint")
        if pair in seen_fp:
            errs.append(f"document {n}: (normalization, document_fingerprint) recorded twice")
        seen_fp.add(pair)
        if d.get("status") not in DOC_STATUS:
            errs.append(f"document {n}: invalid status")
        acc = d.get("accepted_by_decision")
        if (d.get("status") == "accepted") != (isinstance(acc, str) and bool(DEC_ID.match(acc))):
            errs.append(f"document {n}: accepted_by_decision must be a decision id exactly when accepted")
    doc_status = {d.get("doc_seq"): d.get("status") for d in docs if isinstance(d, dict)}
    # entries
    entries, keys = data["entries"], data["keys"]
    seen_ids: dict[str, str] = {}

    def claim(i, where):
        if not isinstance(i, str) or not RANDOM_ID.match(i):
            errs.append(f"{where}: invalid id {i!r}")
        elif i in seen_ids:
            errs.append(f"{where}: id {i} already used by {seen_ids[i]}")
        else:
            seen_ids[i] = where

    for iid, e in entries.items():
        if not isinstance(e, dict):
            errs.append(f"{iid}: entry is not an object")
            continue
        kind = e.get("kind")
        if kind not in ID_PREFIX:
            errs.append(f"{iid}: invalid kind {kind!r}")
            continue
        if e.get("item_id") != iid or not iid.startswith(ID_PREFIX[kind] + "_"):
            errs.append(f"{iid}: item_id must equal its key and fit kind {kind}")
        claim(iid, iid)
        opts = e.get("options", [])
        if kind == "reading_passage" and opts:
            errs.append(f"{iid}: a passage has no options")
        if [o.get("slot") for o in opts] != list(range(1, len(opts) + 1)):
            errs.append(f"{iid}: option slots must be 1..n in order")
        for o in opts:
            claim(o.get("option_id"), f"{iid}/option")
            if not str(o.get("option_id", "")).startswith("opt_"):
                errs.append(f"{iid}: option id prefix")
            if not isinstance(o.get("text_fp"), str) or not SHA256.match(o["text_fp"]):
                errs.append(f"{iid}: option text_fp must be a sha256")
            if o.get("status") not in ("active", "retired"):
                errs.append(f"{iid}: invalid option status")
        for o in e.get("retired_option_ids", []):
            claim(o.get("option_id"), f"{iid}/retired_option")             # O-5: one text_fp per option id
            if not isinstance(o.get("text_fp"), str) or not SHA256.match(o["text_fp"]) or not o.get("reason"):
                errs.append(f"{iid}: retired option needs text_fp and reason")
        status, key = e.get("status"), e.get("item_key")
        if status not in ("active", "retired"):
            errs.append(f"{iid}: invalid status")
        if (status == "retired") != bool(e.get("retired_reason")):
            errs.append(f"{iid}: retired_reason must be set exactly when retired")
        if status == "retired" and (key is not None or any(o.get("status") != "retired" for o in opts)):
            errs.append(f"{iid}: a retired entry has no key and only retired options")
        if e.get("presence") not in ("present", "missing"):
            errs.append(f"{iid}: invalid presence")
        if key is not None:
            try:
                code, ksrc, _ = parse_docx_key(key)
                if ksrc != src:
                    errs.append(f"{iid}: key of another source")
                if code != "dr" and code != DOCX_KIND_CODE[kind]:
                    errs.append(f"{iid}: key {key} does not fit kind {kind}")
            except RegistryError as x:
                errs.append(f"{iid}: {x}")
            if keys.get(key) != iid:
                errs.append(f"{iid}: current key {key} is not indexed to it")
            if e.get("presence") != "present" or status != "active":
                errs.append(f"{iid}: only active present entries hold a key")
        hist = e.get("key_history")
        if not isinstance(hist, list) or not hist:
            errs.append(f"{iid}: key_history required")
        else:
            for h in hist:
                try:
                    parse_docx_key(h.get("item_key"))
                except (RegistryError, AttributeError):
                    errs.append(f"{iid}: key_history entry with an invalid key")
            if key is not None and hist[-1].get("item_key") != key:
                errs.append(f"{iid}: last key_history entry must be the current key")
        if kind == "reading_question":
            pid = e.get("parent_id")
            if not isinstance(entries.get(pid), dict) or entries[pid].get("kind") != "reading_passage":
                errs.append(f"{iid}: parent_id must name a passage entry")
        elif e.get("parent_id") is not None:
            errs.append(f"{iid}: a passage has no parent")
        obs = e.get("observations")
        if not isinstance(obs, list) or not obs:
            errs.append(f"{iid}: at least one observation required")
        else:
            for o in obs:
                if o.get("doc_seq") not in doc_status:
                    errs.append(f"{iid}: observation of an unknown document")
                if not isinstance(o.get("group_fingerprint"), str) or not SHA256.match(o["group_fingerprint"]):
                    errs.append(f"{iid}: observation without group_fingerprint (RV-08)")
    for k, iid in keys.items():
        if not isinstance(entries.get(iid), dict) or entries[iid].get("item_key") != k:
            errs.append(f"keys: {k} -> {iid} is not that entry's current key")
    # census baseline
    cb = data.get("census_baseline")
    if cb is not None:
        if not isinstance(cb, dict) or not isinstance(cb.get("census"), dict):
            errs.append("census_baseline: malformed")
        else:
            if cb.get("baseline_sha256") != census_sha256(cb["census"]):
                errs.append("census_baseline: baseline_sha256 does not match the census (damaged)")
            if doc_status.get(cb.get("doc_seq")) != "accepted":
                errs.append("census_baseline: must reference an accepted document")
            if not isinstance(cb.get("set_by_decision"), str) or not DEC_ID.match(cb["set_by_decision"]):
                errs.append("census_baseline: set_by_decision must be a decision id")
            if cb.get("normalization") != NORMALIZATION:
                errs.append("census_baseline: normalization")
    for i, p in enumerate(data["proposals"]):
        if not isinstance(p, dict) or not {"proposal_id", "candidate", "reason", "status"} <= set(p):
            errs.append(f"proposal #{i}: missing fields")
        elif p["status"] not in PROPOSAL_STATUS:
            errs.append(f"proposal #{i}: invalid status {p['status']!r}")
    for i, p in enumerate(data["plans"]):
        if not isinstance(p, dict) or p.get("status") not in PLAN_STATUS or not DEC_ID.match(str(p.get("decision"))):
            errs.append(f"plan #{i}: needs plan_id, a final status and its decision id")
    errs += _chain_problems(data)
    errs += _supersession_problems(data)
    return errs


def _chain_problems(data: dict) -> list[str]:
    """§3.10 invariants: a proposal's chain_id names an existing chain that lists it; an open chain's members (the
    key_held proposals) are open; a deferred chain's proposals are all deferred and a decided chain's all decided,
    each naming the chain's decision; a deferred or decided chain names a decision id."""
    errs = []
    props = {p.get("proposal_id"): p for p in data["proposals"] if isinstance(p, dict)}
    chains = {}
    for i, ch in enumerate(data["chains"]):
        need = {"chain_id", "plan_id", "members", "roots", "proposals", "cyclic", "involved", "key_set",
                "state_sha256", "status", "decision", "decisions"}
        if not isinstance(ch, dict) or set(ch) - {"superseded_by"} != need or \
                (("superseded_by" in ch) != (ch.get("status") == "superseded")):
            errs.append(f"chain #{i}: fields must be {sorted(need)}")
            continue
        cid = ch["chain_id"]
        if not isinstance(cid, str) or not re.match(r"^chain_[0-9a-f]{24}$", cid) or cid in chains:
            errs.append(f"chain #{i}: invalid or repeated chain_id")
            continue
        chains[cid] = ch
        if ch["status"] not in CHAIN_STATUS:
            errs.append(f"{cid}: invalid status")
            continue
        if (ch["status"] == "open") != (ch["decision"] is None) or \
                (ch["decision"] is not None and not DEC_ID.match(str(ch["decision"]))):
            errs.append(f"{cid}: a decision id exactly when deferred or decided")
        if (ch["status"] == "decided") != (ch["decisions"] is not None):
            errs.append(f"{cid}: the recorded decisions exactly when decided")
        for pid in ch["proposals"]:
            p = props.get(pid)
            if p is None or p.get("chain_id") != cid:
                errs.append(f"{cid}: proposal {pid} missing or not linked to the chain")
                continue
            if ch["status"] == "open" and p.get("reason") == "key_held" and p.get("status") != "open":
                errs.append(f"{cid}: member {pid} of an open chain must be open")
            if ch["status"] in ("deferred", "decided", "superseded") and (p.get("status") != ch["status"]
                                                             or p.get("decision") != ch["decision"]):
                errs.append(f"{cid}: proposal {pid} must be {ch['status']} by the chain decision")
    for pid, p in props.items():
        cid = p.get("chain_id")
        if cid is not None and (cid not in chains or pid not in chains[cid]["proposals"]):
            errs.append(f"proposal {pid}: chain_id {cid} names no chain listing it")
        if p.get("reason") == "key_held":
            d = p.get("demoted_from")
            if not isinstance(d, dict) or d.get("level") not in ("L3", "L4", "new", "new_directive") or \
                    not isinstance(d.get("evidence"), dict) or \
                    (d["level"] in ("L3", "L4") and not (isinstance(d.get("item_id"), str) and
                                                       d["evidence"].get("match") == "exact_unique_in_passage")):
                errs.append(f"proposal {pid}: key_held needs demoted_from with the original level, item_id and "
                            "match evidence (§3.3)")
    return errs


def _supersession_problems(data: dict) -> list[str]:
    """Spec §2 invariant 8 and remediation §10.6: a superseded proposal or chain names the reconciliation_confirmed
    decision and the confirmed plan that superseded it, and that plan's recorded `supersedes` lists it; a confirmed
    plan's `supersedes` lists only records superseded by its own decision, and its hash and count match the list."""
    errs = []
    plans = {p.get("plan_id"): p for p in data["plans"] if isinstance(p, dict)}
    for p in plans.values():
        if "supersedes" not in p and "supersedes_sha256" not in p and "supersedes_count" not in p:
            continue                                        # a plan record written before rev. 3.2 (tests only)
        sup = p.get("supersedes")
        if not isinstance(sup, dict) or set(sup) != {"chains", "proposals"} or \
                not all(isinstance(sup[k], list) and sup[k] == sorted(set(sup[k])) for k in sup):
            errs.append(f"plan {p.get('plan_id')}: supersedes must be two sorted lists without duplicates")
            continue
        if p.get("supersedes_sha256") != hashlib.sha256(canonical_json(sup)).hexdigest() or \
                p.get("supersedes_count") != len(sup["chains"]) + len(sup["proposals"]):
            errs.append(f"plan {p.get('plan_id')}: supersedes_sha256 / supersedes_count do not match its supersedes")
        if p.get("status") != "confirmed" and (sup["chains"] or sup["proposals"]):
            errs.append(f"plan {p.get('plan_id')}: only a confirmed plan supersedes records")
        recs = {"proposals": {x.get("proposal_id"): x for x in data["proposals"] if isinstance(x, dict)},
                "chains": {x.get("chain_id"): x for x in data["chains"] if isinstance(x, dict)}}
        for kind in ("proposals", "chains"):
            for rid in sup[kind]:
                r = recs[kind].get(rid)
                if r is None or r.get("status") != "superseded" or r.get("decision") != p.get("decision") or \
                        r.get("superseded_by") != p.get("plan_id"):
                    errs.append(f"plan {p.get('plan_id')}: {rid} is not superseded by this plan's decision")
    for kind, idf in (("proposals", "proposal_id"), ("chains", "chain_id")):
        for r in data[kind]:
            if not isinstance(r, dict):
                continue
            if r.get("status") == "superseded":
                plan = plans.get(r.get("superseded_by"))
                if plan is None or plan.get("status") != "confirmed" or plan.get("decision") != r.get("decision") or \
                        r.get(idf) not in ((plan.get("supersedes") or {}).get(kind) or []):
                    errs.append(f"{r.get(idf)}: superseded must name the confirmed plan and decision that list it")
                if not isinstance(r.get("decision"), str) or not DEC_ID.match(r["decision"]):
                    errs.append(f"{r.get(idf)}: a superseded record names its decision id")
            elif "superseded_by" in r:
                errs.append(f"{r.get(idf)}: superseded_by only on a superseded record")
    return errs


class DocxRegistry:
    """A validated DOCX registry document (in memory)."""

    def __init__(self, data: dict):
        errs = check_docx_registry(data)
        if errs:
            raise DocxRegistryError("invalid DOCX registry: " + "; ".join(errs))
        self.data = data

    @classmethod
    def new(cls, source_id: str) -> "DocxRegistry":
        return cls({"schema": REGISTRY_SCHEMA_DOCX, "source_id": validate_source_id(source_id),
                    "source_kind": "docx", "documents": [], "census_baseline": None, "entries": {}, "keys": {},
                    "proposals": [], "plans": [], "log_checkpoint": {"lines": 0, "tip_sha256": GENESIS},
                    "chains": []})

    @classmethod
    def from_bytes(cls, raw: bytes, source_id: str) -> "DocxRegistry":
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception as x:
            raise DocxRegistryError(f"registry is not JSON ({x})")
        if not isinstance(data, dict) or data.get("source_id") != source_id:
            raise DocxRegistryError(f"registry does not belong to {source_id!r}")
        return cls(data)

    def to_bytes(self) -> bytes:
        errs = check_docx_registry(self.data)
        if errs:
            raise DocxRegistryError("refusing to serialise an invalid registry: " + "; ".join(errs))
        return (json.dumps(self.data, sort_keys=True, ensure_ascii=False, indent=1) + "\n").encode("utf-8")

    def copy(self) -> "DocxRegistry":
        return DocxRegistry(copy.deepcopy(self.data))

    @property
    def source_id(self) -> str:
        return self.data["source_id"]

    def sha256(self) -> str:
        return registry_sha256(self.data)

    def all_ids(self) -> set[str]:
        ids = set()
        for e in self.data["entries"].values():
            ids.add(e["item_id"])
            ids.update(o["option_id"] for o in e.get("options", []))
            ids.update(o["option_id"] for o in e.get("retired_option_ids", []))
        return ids

    def new_id(self, prefix: str, taken: set[str], reserved=()) -> str:
        """A new random ID avoiding the registry IDs, `taken`, and the caller's reserved set (spec rev. 3.2 §2.1:
        IDs named by the decision log or attestations)."""
        i = random_id(prefix, self.all_ids() | taken | set(reserved))
        taken.add(i)
        return i

    def entry(self, item_id: str) -> dict | None:
        return self.data["entries"].get(item_id)

    def owner(self, key: str) -> str | None:
        return self.data["keys"].get(key)

    def document(self, doc_seq: int) -> dict | None:
        docs = self.data["documents"]
        return docs[doc_seq - 1] if 1 <= doc_seq <= len(docs) else None

    def accepted_documents(self) -> list[dict]:
        return [d for d in self.data["documents"] if d["status"] == "accepted"]

    def latest_accepted(self) -> dict | None:
        acc = self.accepted_documents()
        return acc[-1] if acc else None

    def open_proposals(self, item_id: str | None = None) -> list[dict]:
        return [p for p in self.data["proposals"] if p["status"] in ("open", "deferred")
                and (item_id is None or item_id in p.get("entry_candidates", [])
                     or item_id == (p.get("demoted_from") or {}).get("item_id"))]

    def last_accepted_observation(self, e: dict) -> dict | None:
        acc = {d["doc_seq"] for d in self.accepted_documents()}
        obs = [o for o in e["observations"] if o["doc_seq"] in acc]
        return obs[-1] if obs else None

    def baseline_valid(self) -> bool:
        """CB-7: absent -> False (L1/L2 unavailable); an invalid one never loads (check_docx_registry)."""
        return self.data.get("census_baseline") is not None


def scan_duplicate_sources(root: str | Path, source_id: str, source_sha256: str, document_fingerprint: str) -> None:
    """RV-07 / E-01: refuse when another DOCX source under the same root already holds this file hash or document
    fingerprint. Read-only. An unreadable other registry also refuses (fail-closed)."""
    base = Path(root) / "ingest" / "s4"
    if not base.is_dir():
        return
    for d in sorted(base.iterdir()):
        if d.name == source_id or not (d / "id_registry.json").exists():
            continue
        try:
            other = json.loads((d / "id_registry.json").read_bytes().decode("utf-8"))
            docs = other["documents"]
        except Exception as x:
            raise DocxRegistryError(f"cannot read registry of {d.name} for the duplicate check ({x}); refusing")
        for doc in docs:
            if doc.get("source_sha256") == source_sha256 or doc.get("document_fingerprint") == document_fingerprint:
                raise DocxRegistryError(f"document already recorded under source {d.name!r}; never merged (RV-07)")
