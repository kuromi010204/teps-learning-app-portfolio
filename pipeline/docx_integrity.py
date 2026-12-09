"""Integrity rules of DOCX Registry v2 (REGISTRY_V2_FINAL_SPEC.md rev. 3.2 §2.1, §6.3, §7.4.1; remediation amendment 3).

Pure functions only; nothing here reads or writes files. Used by `pipeline.docx_matching` (plan computation and
application) and `pipeline.docx_workspace` (confirmation, chain decisions and log replay).

- Hash and ID computations in calculation order, without cycles (§2.1): `registry_sha256` → `supersedes_sha256` /
  `supersedes_count` → `plan_sha256` (the plan body) → `plan_id` → `chain_id` (D-6: all nodes) → proposal IDs.
  The derived fields `plan_sha256`, `plan_id` and every `chain_id` are never inside the body they derive from.
- A6: a plan is re-verified from its body at confirmation and at replay (`verify_plan`, `verify_confirmed_target`).
- C: the normalised `supersedes` object and its count (§7.4.1).
- `assigned_ids` rules 1–6 and the reserved-ID set (§2.1, §6.3).
- E: chain records and `chain_decided` / `chain_deferred` targets (§6.3).

Error codes: E-38 integrity or confirmation failure; E-14 the registry is not the state the plan requires; E-33 the
chain's registry state changed; E-36 automatic application of a plan with supersession targets; E-37 a decision on a
superseded record. Every error is a `DocxIntegrityError` (a `DocxRegistryError`) whose `code` names the case.
"""

from __future__ import annotations

import hashlib
import re

from contracts.hashes import canonical_json
from pipeline.docx_registry import DocxRegistryError
from pipeline.s4_registry import RANDOM_ID

__all__ = ["BODY_KEYS", "DocxIntegrityError", "ID_TOKEN", "UNDECIDED", "check_assigned", "check_chain_line",
           "chain_id_of", "chain_nodes", "expected_supersedes", "finish_plan", "ids_named", "normalize_supersedes",
           "plan_body", "plan_has_targets", "plan_sha256_of", "proposal_id_of", "required_for_chain",
           "required_for_plan", "reserved_ids", "assigned_shape_problems", "supersedes_values", "verify_chain_record",
           "verify_confirmed_target", "verify_plan"]

BODY_KEYS = ("doc_seq", "document", "registry_sha256", "items", "missing", "census_warnings", "chains",
             "supersedes", "supersedes_sha256", "supersedes_count")
DERIVED_KEYS = ("plan_sha256", "plan_id")
UNDECIDED = ("open", "deferred")
CHAIN_ID = re.compile(r"^chain_[0-9a-f]{24}$")
PROP_ID = re.compile(r"^prop_[0-9A-Za-z_]+$")          # §7.4.1 "prop_…"; generated IDs are prop_ + 24 hex
PLAN_ID = re.compile(r"^plan_[0-9a-f]{24}$")
SHA = re.compile(r"^[0-9a-f]{64}$")
ID_TOKEN = re.compile(r"^(rdp|rdq|opt)_[0-9A-HJKMNP-TV-Z]{26}$")
ITEM_PREFIX = {"reading_passage": "rdp", "reading_question": "rdq"}


class DocxIntegrityError(DocxRegistryError):
    """An integrity rule of rev. 3.2 refused the operation; nothing is applied. `code` is E-14, E-33, E-36, E-37 or
    E-38."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(f"{message} ({code})")


def _e38(message: str) -> DocxIntegrityError:
    return DocxIntegrityError("E-38", message)


def _sha(obj) -> str:
    return hashlib.sha256(canonical_json(obj)).hexdigest()


# ------------------------------------------------------------------ IDs (§2.1)

def plan_id_of(plan_sha256: str) -> str:
    return "plan_" + plan_sha256[:24]


def chain_nodes(chain: dict) -> list[str]:
    """D-6: the candidate keys of all chain nodes, roots and members together, sorted."""
    return sorted(list(chain["members"]) + list(chain["roots"]))


def chain_id_of(plan_id: str, nodes) -> str:
    """D-6 (§2.1, remediation §11.2): a plain string join over the sorted node keys, SHA-256 of its UTF-8 bytes."""
    return "chain_" + hashlib.sha256((plan_id + "|" + "|".join(sorted(nodes))).encode("utf-8")).hexdigest()[:24]


def proposal_id_of(plan_id: str, key: str) -> str:
    return "prop_" + _sha({"plan": plan_id, "key": key})[:24]


# ------------------------------------------------------------------ supersedes (C, §7.4.1)

def normalize_supersedes(proposal_ids, chain_ids) -> dict:
    return {"chains": sorted(set(chain_ids)), "proposals": sorted(set(proposal_ids))}


def expected_supersedes(data: dict) -> dict:
    """§10.2: every open or deferred proposal and chain of the registry (one registry holds one source)."""
    return normalize_supersedes([p["proposal_id"] for p in data["proposals"] if p.get("status") in UNDECIDED],
                                [c["chain_id"] for c in data["chains"] if c.get("status") in UNDECIDED])


def _supersedes_shape(sup) -> None:
    if not isinstance(sup, dict) or set(sup) != {"chains", "proposals"}:
        raise _e38("supersedes must be an object with exactly the keys 'chains' and 'proposals'")
    for name, pat in (("chains", CHAIN_ID), ("proposals", PROP_ID)):
        lst = sup[name]
        if not isinstance(lst, list) or not all(isinstance(x, str) for x in lst):
            raise _e38(f"supersedes.{name} must be a list of strings")
        bad = [x for x in lst if not pat.match(x)]
        if bad:
            raise _e38(f"supersedes.{name}: {bad[0]!r} is not of the right form (wrong list?)")
        if len(set(lst)) != len(lst):
            raise _e38(f"supersedes.{name} lists a record twice")
        if lst != sorted(lst):
            raise _e38(f"supersedes.{name} is not sorted")


def supersedes_values(sup) -> tuple[str, int]:
    """(supersedes_sha256, supersedes_count) of a normalised object, computed from the same object. The count is the
    number of distinct records whose status changes to `superseded`: len(proposals) + len(chains)."""
    _supersedes_shape(sup)
    return _sha(sup), len(sup["proposals"]) + len(sup["chains"])


def plan_has_targets(plan: dict) -> bool:
    sup = plan.get("supersedes") if isinstance(plan, dict) else None
    return isinstance(sup, dict) and bool(sup.get("proposals") or sup.get("chains"))


def check_supersedes_against(data: dict, sup: dict) -> None:
    """§7.4.1 content rules against the registry the plan is applied to: every element an open or deferred record of
    this source; every chain listed with all its proposals; no undecided record left out (§10.2). E-38."""
    _supersedes_shape(sup)
    props = {p["proposal_id"]: p for p in data["proposals"]}
    chains = {c["chain_id"]: c for c in data["chains"]}
    for pid in sup["proposals"]:
        p = props.get(pid)
        if p is None or p.get("status") not in UNDECIDED:
            raise _e38(f"supersedes names {pid}, which is not an open or deferred proposal of this source")
    for cid in sup["chains"]:
        c = chains.get(cid)
        if c is None or c.get("status") not in UNDECIDED:
            raise _e38(f"supersedes names {cid}, which is not an open or deferred chain of this source")
        left = sorted(set(c["proposals"]) - set(sup["proposals"]))
        if left:
            raise _e38(f"supersedes lists chain {cid} without its proposals {left[:3]}")
    for pid in sup["proposals"]:
        cid = props[pid].get("chain_id")
        if cid is not None and cid not in sup["chains"]:
            raise _e38(f"supersedes lists proposal {pid} of chain {cid} without the chain")
    if sup != expected_supersedes(data):
        raise _e38("supersedes is not the set of open and deferred proposals and chains of this source")


# ------------------------------------------------------------------ the plan body and A6 (§2.1, §6.3)

def plan_body(plan: dict) -> dict:
    """The hashed body: exactly BODY_KEYS, every chain without its chain_id. Any other field is refused (E-38)."""
    if not isinstance(plan, dict):
        raise _e38("plan is not an object")
    missing = [k for k in BODY_KEYS if k not in plan]
    extra = sorted(set(plan) - set(BODY_KEYS) - set(DERIVED_KEYS))
    if missing or extra:
        raise _e38(f"plan fields differ from the plan body: missing {missing}, extra {extra}")
    chains = plan["chains"]
    if not isinstance(chains, list) or not all(isinstance(c, dict) for c in chains):
        raise _e38("plan.chains must be a list of objects")
    body = {k: plan[k] for k in BODY_KEYS}
    body["chains"] = [{k: v for k, v in c.items() if k != "chain_id"} for c in chains]
    return body


def plan_sha256_of(body: dict) -> str:
    return _sha(body)


def finish_plan(body: dict) -> dict:
    """The recorded plan: the body plus plan_sha256, plan_id and every chain_id, computed in that order."""
    sha = plan_sha256_of(body)
    pid = plan_id_of(sha)
    chains = [dict(c, chain_id=chain_id_of(pid, chain_nodes(c))) for c in body["chains"]]
    return dict(body, chains=chains, plan_sha256=sha, plan_id=pid)


def verify_plan(plan: dict) -> None:
    """A6 items 1-3 and 5: recompute plan_sha256, plan_id, every chain_id and the supersedes values from the body and
    compare them with the recorded ones. Any mismatch → E-38."""
    body = plan_body(plan)
    sup_sha, sup_count = supersedes_values(body["supersedes"])
    if body["supersedes_sha256"] != sup_sha or body["supersedes_count"] != sup_count or \
            isinstance(body["supersedes_count"], bool):
        raise _e38("supersedes_sha256 / supersedes_count do not match the supersedes object")
    if not isinstance(body["registry_sha256"], str) or not SHA.match(body["registry_sha256"]):
        raise _e38("plan.registry_sha256 is not a sha256")
    sha = plan_sha256_of(body)
    if plan.get("plan_sha256") != sha:
        raise _e38("the plan body does not reproduce plan_sha256")
    pid = plan_id_of(sha)
    if plan.get("plan_id") != pid:
        raise _e38("plan_id is not derived from plan_sha256")
    seen: set[str] = set()
    for c in plan["chains"]:
        for k in ("members", "roots"):
            if not isinstance(c.get(k), list) or not all(isinstance(x, str) for x in c[k]):
                raise _e38(f"chain {k} must be a list of candidate keys")
        nodes = chain_nodes(c)
        if not nodes or len(set(nodes)) != len(nodes) or seen & set(nodes):
            raise _e38("chains must have distinct, disjoint, non-empty node sets")
        seen |= set(nodes)
        if c.get("chain_id") != chain_id_of(pid, nodes):
            raise _e38("a chain_id does not recompute from plan_id and the chain's nodes (D-6)")


def verify_confirmed_target(target: dict) -> dict:
    """A6 items 1, 2 and 4 for a reconciliation_confirmed target: the plan verifies, and the target's plan_id,
    plan_sha256 and registry_sha256 equal the plan's own. Returns the plan. E-38."""
    if not isinstance(target, dict) or not isinstance(target.get("plan"), dict):
        raise _e38("reconciliation_confirmed target has no plan object")
    plan = target["plan"]
    verify_plan(plan)
    if target.get("plan_sha256") != plan["plan_sha256"]:
        raise _e38("target.plan_sha256 differs from the plan's")
    if target.get("plan_id") != plan["plan_id"]:
        raise _e38("target.plan_id differs from target.plan.plan_id")
    if target.get("registry_sha256") != plan["registry_sha256"]:
        raise _e38("target.registry_sha256 differs from the plan's registry_sha256")
    return plan


# ------------------------------------------------------------------ assigned_ids (§6.3) and reserved IDs (§2.1)

def ids_named(obj) -> set[str]:
    """Every item or option ID named anywhere in `obj` (values and object keys)."""
    out: set[str] = set()
    stack = [obj]
    while stack:
        x = stack.pop()
        if isinstance(x, str):
            if ID_TOKEN.match(x):
                out.add(x)
        elif isinstance(x, dict):
            stack.extend(x.keys())
            stack.extend(x.values())
        elif isinstance(x, list):
            stack.extend(x)
    return out


def registry_ids(data: dict) -> set[str]:
    ids: set[str] = set()
    for e in data["entries"].values():
        ids.add(e["item_id"])
        ids.update(o["option_id"] for o in e.get("options", []))
        ids.update(o["option_id"] for o in e.get("retired_option_ids", []))
    return ids


def reserved_ids(data: dict, lines=(), attestations=()) -> set[str]:
    """§2.1: every item and option ID of the registry (retired ones included), every ID named by a decision-log line,
    and every ID named by a recorded attestation. (The recorded attestation format holds only `sheet_sha256`, so
    today it names no ID; the scan stays so that a later format is covered.)"""
    return registry_ids(data) | ids_named(list(lines)) | ids_named(list(attestations))


def assigned_shape_problems(assigned) -> list[str]:
    """Rules 3 (form, prefix rdp/rdq/opt) and 4 (no ID twice within the line); the checks that need no registry."""
    if not isinstance(assigned, dict):
        return ["assigned_ids must be an object (E-38)"]
    p, seen = [], set()
    for k, v in assigned.items():
        if not isinstance(v, dict) or set(v) != {"item_id", "option_ids"}:
            p.append(f"assigned_ids[{k!r}] must be {{item_id, option_ids}} (E-38)")
            continue
        iid, opts = v["item_id"], v["option_ids"]
        if not isinstance(iid, str) or not RANDOM_ID.match(iid) or not iid.startswith(("rdp_", "rdq_")):
            p.append(f"assigned_ids[{k!r}].item_id {iid!r} is not an rdp_/rdq_ ID (E-38)")
        if not isinstance(opts, list) or not all(isinstance(o, str) and RANDOM_ID.match(o) and o.startswith("opt_")
                                                 for o in opts):
            p.append(f"assigned_ids[{k!r}].option_ids must be a list of opt_ IDs (E-38)")
            opts = []
        for i in [iid] + list(opts):
            if isinstance(i, str):
                if i in seen:
                    p.append(f"assigned_ids names {i} twice within the line (E-38)")
                seen.add(i)
    return p


def required_for_plan(plan: dict) -> dict:
    """Rule 1 for reconciliation_confirmed: candidate key → (kind, option count) of every `new` / `new_directive`."""
    out = {}
    for it in plan["items"]:
        if it["level"] in ("new", "new_directive"):
            c = it["candidate"]
            out[c["item_key"]] = (c["kind"], len(c.get("options", [])))
    return out


def required_for_chain(data: dict, chain: dict) -> dict:
    """Rule 1 for chain_decided: proposal ID → (kind, option count) of every proposal of the chain."""
    props = {p["proposal_id"]: p for p in data["proposals"]}
    return {pid: (props[pid]["candidate"]["kind"], len(props[pid]["candidate"].get("options", [])))
            for pid in chain["proposals"]}


def check_assigned(assigned, required: dict, reserved: set) -> None:
    """Rules 1-5 (§6.3): exactly the required keys; a missing ID is never replaced; form and prefix by kind; option
    count; no ID twice; no reserved ID. Rule 6 (no overwrite) is checked where an entry is created. E-38."""
    problems = assigned_shape_problems(assigned)
    if problems:
        raise _e38("assigned_ids: " + "; ".join(x.replace(" (E-38)", "") for x in problems))
    missing = sorted(set(required) - set(assigned))
    extra = sorted(set(assigned) - set(required))
    if missing:
        raise _e38(f"assigned_ids lacks the required key(s) {missing[:3]}; a missing ID is never generated")
    if extra:
        raise _e38(f"assigned_ids has key(s) {extra[:3]} that match no new item or chain proposal")
    for k, (kind, n) in required.items():
        v = assigned[k]
        if not v["item_id"].startswith(ITEM_PREFIX[kind] + "_"):
            raise _e38(f"assigned_ids[{k!r}].item_id has the wrong prefix for a {kind}")
        if len(v["option_ids"]) != n:
            raise _e38(f"assigned_ids[{k!r}] has {len(v['option_ids'])} option IDs, the candidate has {n} options")
        clash = sorted(({v["item_id"]} | set(v["option_ids"])) & reserved)
        if clash:
            raise _e38(f"assigned_ids[{k!r}] uses the reserved ID {clash[0]} (registry, retired, log or attestation)")


# ------------------------------------------------------------------ chains (E, §6.3)

def verify_chain_record(data: dict, chain: dict) -> None:
    """E items 2-3: the chain_id recomputes from its plan and nodes (D-6), its plan is a confirmed plan of the
    registry, and its roots, members and proposals agree with that plan's proposals. E-38."""
    nodes = chain_nodes(chain)
    if not nodes or len(set(nodes)) != len(nodes) or set(chain["members"]) & set(chain["roots"]):
        raise _e38(f"chain {chain['chain_id']}: roots and members must be distinct, non-empty")
    if chain["chain_id"] != chain_id_of(chain["plan_id"], nodes):
        raise _e38(f"chain {chain['chain_id']} does not recompute from its plan and nodes (D-6)")
    if not any(p.get("plan_id") == chain["plan_id"] and p.get("status") == "confirmed" for p in data["plans"]):
        raise _e38(f"chain {chain['chain_id']}: its plan {chain['plan_id']} is not a confirmed plan of the registry")
    expected = sorted(proposal_id_of(chain["plan_id"], k) for k in nodes)
    if sorted(chain["proposals"]) != expected:
        raise _e38(f"chain {chain['chain_id']}: its proposals do not match its plan's roots and members")
    props = {p["proposal_id"]: p for p in data["proposals"]}
    members = set(chain["members"])
    for k in nodes:
        p = props.get(proposal_id_of(chain["plan_id"], k))
        if p is None or p.get("chain_id") != chain["chain_id"] or p.get("plan_id") != chain["plan_id"] or \
                p["candidate"]["item_key"] != k or (p.get("reason") == "key_held") != (k in members):
            raise _e38(f"chain {chain['chain_id']}: proposal for {k} is missing or does not agree with the chain")


def check_chain_line(data: dict, kind: str, target: dict, *, reserved: set | None, state_now: str) -> dict:
    """E items 1-6 for a `chain_decided` / `chain_deferred` target against the registry state (the chain record
    created by the earlier plan line). `state_now` is chain_state_sha256 of the current registry for this chain.
    Returns the chain record."""
    if not isinstance(target, dict) or not isinstance(target.get("chain_id"), str):
        raise _e38(f"{kind} target has no chain_id")
    ch = next((c for c in data["chains"] if c["chain_id"] == target["chain_id"]), None)
    if ch is None:
        raise _e38(f"{kind} names key chain {target['chain_id']}, which the registry state does not contain")
    if ch["status"] == "superseded":
        raise DocxIntegrityError("E-37", f"key chain {ch['chain_id']} was superseded by plan "
                                         f"{ch.get('superseded_by')}; decide in that plan")
    verify_chain_record(data, ch)
    if target.get("state_sha256") != ch["state_sha256"]:
        raise _e38(f"{kind}: target.state_sha256 differs from the chain record's")
    if state_now != ch["state_sha256"]:
        raise DocxIntegrityError("E-33", f"key chain {ch['chain_id']}: its entries or keys changed since the plan")
    if kind == "chain_deferred":
        if target.get("deferred_by") not in ch["proposals"]:
            raise _e38("chain_deferred: deferred_by is not a proposal of the chain")
        return ch
    if target.get("plan_id") != ch["plan_id"]:
        raise _e38("chain_decided: target.plan_id differs from the chain's plan")
    dec = target.get("decisions")
    if not isinstance(dec, dict) or set(dec) != set(ch["proposals"]):
        raise _e38("chain_decided: decisions must name exactly the chain's proposals, none missing and none extra")
    if reserved is not None:
        check_assigned(target.get("assigned_ids"), required_for_chain(data, ch), reserved)
    return ch
