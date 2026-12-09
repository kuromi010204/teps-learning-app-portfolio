"""DOCX re-collection matching and reconciliation plans (REGISTRY_V2_FINAL_SPEC.md rev. 2, §4, §5, D-NEW-1,
D-NEW-2, O-1…O-5). Pure: functions take a registry document and return a plan or a new registry document;
nothing is written here.

Input `run document` (built by the future DOCX parser; tests build it synthetically):

    {"source_sha256", "normalization": "docnorm/1", "document_fingerprint", "paragraph_count", "parser_version",
     "census": {...} | None,
     "groups": [{"group_ordinal", "group_fingerprint", "directive_class", "group_census": {...} | None,
                 "passage": {"item_key", "content_fingerprint", "anchor"},
                 "questions": [{"item_key", "content_fingerprint", "options": [{"slot", "text_fp"}],
                                "answer_slot", "anchor"}]}]}

Levels (§5.2): L0 same accepted file; L1 same document fingerprint as the latest accepted document with a clean
census; L2 the nine conditions of §5.3; L3/L4 bulk (confirmed with the plan); `new_directive` = D-NEW-1 (new ID);
L5 individual proposals; `missing` for entries not observed. Similarity is never used here: a caller may pass a
`ranker` that only ORDERS existing entries for an L5 `similar` proposal (§5.4).

Key chains (REGISTRY_V2_RISK_REMEDIATION.md §3, §11): an item demoted to L5 `key_held` keeps its original level,
matched entry and match evidence in `demoted_from`. The plan records the key chains and whether they are cyclic; a
chain is decided atomically by `decide_chain` (all its keys detached first, then assigned) or deferred as a whole.
D-5: a chain is every weakly connected component of the waits-for graph over the plan's own L5 items that has at
least one edge (root-only chains included). D-6: `chain_id` derives from `plan_id` and the keys of all chain nodes.

Plan-generation supersession (D-1…D-3, remediation §10; spec rev. 3.2 §7.3, §7.4): every open or deferred proposal and
chain of the source is a supersession target of a new plan, listed in `plan.supersedes` (normalised, with
`supersedes_sha256` and `supersedes_count`, all inside `plan_sha256`). Targets hold no keys and are no graph nodes in
the plan; a plan with targets never takes the L0/L1 path and is never applied automatically (E-36); entries named by
targets fail L2 condition 7. Confirming the plan supersedes the targets and applies the plan in one step.

Integrity (rev. 3.2, `pipeline.docx_integrity`): `apply_plan` re-verifies the plan (A6, E-38), the registry state
(E-14), the `supersedes` object and `assigned_ids` (rules 1-6); `decide_chain` re-verifies the chain record and the
assigned IDs; a missing assigned ID is never replaced by a generated one.
"""

from __future__ import annotations

import copy
import hashlib

from contracts.hashes import canonical_json
from pipeline.docx_integrity import (DocxIntegrityError, check_assigned, check_supersedes_against,
                                     expected_supersedes, finish_plan, plan_has_targets, proposal_id_of,
                                     registry_ids, required_for_chain, required_for_plan, supersedes_values,
                                     verify_chain_record, verify_plan)
from pipeline.docx_registry import (DOCX_KIND_CODE, ID_FIELD, NORMALIZATION, DocxRegistry, DocxRegistryError,
                                    _flatten, census_differences, group_of, parse_docx_key)
from pipeline.s4_registry import SHA256, random_id

__all__ = ["AUTO_LEVELS", "BULK_LEVELS", "apply_plan", "chain_state_sha256", "compute_plan", "decide_chain",
           "decide_proposal", "validate_run_document"]

AUTO_LEVELS = ("L0", "L1", "L2")
BULK_LEVELS = ("L3", "L4", "new", "new_directive")


def _sha(obj) -> str:
    return hashlib.sha256(canonical_json(obj)).hexdigest()


# ------------------------------------------------------------------ input validation

def validate_run_document(doc: dict, source_id: str) -> None:
    def need(cond, msg):
        if not cond:
            raise DocxRegistryError("run document: " + msg)
    need(isinstance(doc, dict), "not an object")
    need(doc.get("normalization") == NORMALIZATION, f"normalization must be {NORMALIZATION} (E-07)")
    for k in ("source_sha256", "document_fingerprint"):
        need(isinstance(doc.get(k), str) and SHA256.match(doc[k]), f"{k} must be a sha256")
    seen_groups, seen_keys = set(), set()
    for g in doc.get("groups", []):
        n = g.get("group_ordinal")
        need(isinstance(n, int) and n >= 1 and n not in seen_groups, f"group ordinal {n!r} invalid or repeated")
        seen_groups.add(n)
        need(isinstance(g.get("group_fingerprint"), str) and SHA256.match(g["group_fingerprint"]),
             f"group {n}: group_fingerprint is required (RV-08)")
        need(isinstance(g.get("directive_class"), str) and g["directive_class"], f"group {n}: directive_class")
        p = g.get("passage") or {}
        code, src, _ = parse_docx_key(p.get("item_key"))
        need(code == "rp" and src == source_id and group_of(p["item_key"]) == n, f"group {n}: passage key")
        need(isinstance(p.get("content_fingerprint"), str) and SHA256.match(p["content_fingerprint"]),
             f"group {n}: passage content_fingerprint")
        need(p["item_key"] not in seen_keys, "duplicate key")
        seen_keys.add(p["item_key"])
        for qn, q in enumerate(g.get("questions", []), start=1):
            code, src, loc = parse_docx_key(q.get("item_key"))
            need(code == "rq" and src == source_id and group_of(q["item_key"]) == n
                 and int(loc.split("|q")[1]) == qn, f"group {n}: question {qn} key must be g…|q{qn:02d}")
            need(q["item_key"] not in seen_keys, "duplicate key")
            seen_keys.add(q["item_key"])
            need(isinstance(q.get("content_fingerprint"), str) and SHA256.match(q["content_fingerprint"]),
                 f"group {n}: question content_fingerprint")
            opts = q.get("options") or []
            need([o.get("slot") for o in opts] == list(range(1, len(opts) + 1)) and opts, f"group {n}: option slots")
            need(all(isinstance(o.get("text_fp"), str) and SHA256.match(o["text_fp"]) for o in opts),
                 f"group {n}: option text_fp")
            need(q.get("answer_slot") is None or q["answer_slot"] in range(1, len(opts) + 1), f"group {n}: answer_slot")


# ------------------------------------------------------------------ helpers

def _cand(g: dict, item: dict, kind: str, parent_key: str | None) -> dict:
    c = {"kind": kind, "item_key": item["item_key"], "content_fingerprint": item["content_fingerprint"],
         "group_fingerprint": g["group_fingerprint"], "group_ordinal": g["group_ordinal"],
         "directive_class": g["directive_class"] if kind == "reading_question" else None,
         "anchor": item.get("anchor") or {"group_ordinal": g["group_ordinal"]}, "parent_key": parent_key}
    if kind == "reading_question":
        c["options"] = [{"slot": o["slot"], "text_fp": o["text_fp"]} for o in item["options"]]
        c["answer_slot"] = item.get("answer_slot")
    return c


def _distinct(c: dict) -> bool:
    fps = [o["text_fp"] for o in c.get("options", [])]
    return len(set(fps)) == len(fps)


def _texts(e_or_c: dict) -> list[str]:
    return [o["text_fp"] for o in e_or_c.get("options", []) if o.get("status", "active") == "active"]


def _matches_entry(reg: DocxRegistry, c: dict) -> dict | None:
    """The entry that holds this key with identical item facts, or None."""
    iid = reg.owner(c["item_key"])
    e = reg.entry(iid) if iid else None
    if not e or e["status"] != "active" or e["presence"] != "present" or e["kind"] != c["kind"]:
        return None
    if e["content_fingerprint"] != c["content_fingerprint"] or _texts(e) != [o["text_fp"] for o in c.get("options", [])]:
        return None
    return e


def _last_obs(reg: DocxRegistry, e: dict) -> dict:
    return reg.last_accepted_observation(e) or e["observations"][-1]


# ------------------------------------------------------------------ plan computation

def compute_plan(reg: DocxRegistry, doc: dict, *, ranker=None) -> dict:
    """The reconciliation plan for one run document. Pure and deterministic."""
    validate_run_document(doc, reg.source_id)
    data = reg.data
    groups = sorted(doc.get("groups", []), key=lambda g: g["group_ordinal"])
    cands: list[dict] = []
    for g in groups:
        p = _cand(g, g["passage"], "reading_passage", None)
        cands.append(p)
        for q in g["questions"]:
            cands.append(_cand(g, q, "reading_question", p["item_key"]))
    # document row
    by_sha = next((d for d in data["documents"] if d["source_sha256"] == doc["source_sha256"]), None)
    by_fp = next((d for d in data["documents"] if (d["normalization"], d["document_fingerprint"])
                  == (doc["normalization"], doc["document_fingerprint"])), None)
    if by_sha and by_fp and by_sha is not by_fp:
        raise DocxRegistryError("file hash and document fingerprint name different recorded documents")
    row = by_sha or by_fp
    doc_seq = row["doc_seq"] if row else len(data["documents"]) + 1
    latest = reg.latest_accepted()
    baseline = data.get("census_baseline")
    if baseline is None:
        census_warnings = ["no census baseline (W-3): L1 and L2 unavailable"]
    elif doc.get("census") is None:
        census_warnings = ["run document has no census"]
    else:
        census_warnings = census_differences(baseline["census"], doc["census"])
    if baseline is not None:                      # CB-4/CB-5: a differing group is a document-wide warning too
        base_flat = _flatten(baseline["census"])
        census_warnings = census_warnings + [
            f"group {g['group_ordinal']}: census differs from the baseline" for g in groups
            if g.get("group_census") is not None and _flatten(g["group_census"]) - base_flat]
    census_clean = not census_warnings
    supersedes = expected_supersedes(data)                # D-1: every open or deferred proposal and chain
    has_targets = bool(supersedes["proposals"] or supersedes["chains"])
    items: list[dict] = []

    def item(c, level, *, item_id=None, reason=None, entry_candidates=()):
        items.append({"candidate": c, "level": level, "item_id": item_id, "reason": reason,
                      "entry_candidates": sorted(entry_candidates)})

    # ---- L0 / L1 (whole document)
    fast = None
    if has_targets:
        pass                                              # D-2 plan rule: no document-level L0/L1 path
    elif row and row["status"] == "accepted" and row["source_sha256"] == doc["source_sha256"]:
        fast = "L0"
    elif latest and (latest["normalization"], latest["document_fingerprint"]) == \
            (doc["normalization"], doc["document_fingerprint"]) and census_clean:
        fast = "L1"
    if fast:
        hits = [_matches_entry(reg, c) for c in cands]
        present = {i for i, e in data["entries"].items() if e["status"] == "active" and e["presence"] == "present"}
        if all(hits) and {e["item_id"] for e in hits} == present:
            for c, e in zip(cands, hits):
                item(c, fast, item_id=e["item_id"])
            return _finish(reg, doc, doc_seq, items, [], census_warnings, (), supersedes)
        census_warnings = census_warnings + [f"E-09: {fast} fast path abandoned (an item does not match its key)"]
    # ---- per group
    gfp_count: dict[str, int] = {}
    for g in groups:
        gfp_count[g["group_fingerprint"]] = gfp_count.get(g["group_fingerprint"], 0) + 1
    baseline_flat = _flatten(baseline["census"]) if baseline else set()
    claimed: set[str] = set()
    for g in groups:
        gc = [c for c in cands if c["group_ordinal"] == g["group_ordinal"]]
        pc, qcs = gc[0], gc[1:]
        warned = baseline is not None and g.get("group_census") is not None and \
            bool(_flatten(g["group_census"]) - baseline_flat)
        l2 = _l2(reg, g, pc, qcs, census_clean, gfp_count)
        if l2:
            for c, e in zip(gc, l2):
                item(c, "L2", item_id=e["item_id"])
                claimed.add(e["item_id"])
            continue
        if warned:
            for c in gc:
                holder = reg.owner(c["item_key"])
                item(c, "L5", reason="census_warning", entry_candidates=[holder] if holder else [])
                if holder:
                    claimed.add(holder)
            continue
        ps = [e for e in data["entries"].values() if e["kind"] == "reading_passage" and e["status"] == "active"
              and e["content_fingerprint"] == pc["content_fingerprint"]]
        dup_run = sum(1 for c in cands if c["kind"] == "reading_passage"
                      and c["content_fingerprint"] == pc["content_fingerprint"]) > 1
        if len(ps) == 1 and not dup_run and ps[0]["item_id"] not in claimed:
            ep = ps[0]
            item(pc, "L3", item_id=ep["item_id"])
            claimed.add(ep["item_id"])
            _questions(reg, g, ep, qcs, item, claimed, ranker)
            continue
        if ps or dup_run:
            item(pc, "L5", reason="ambiguous", entry_candidates=[e["item_id"] for e in ps])
            claimed.update(e["item_id"] for e in ps)
            for c in qcs:
                item(c, "L5", reason="passage_under_review")
            continue
        ranked = list(ranker(pc, reg) if ranker else [])
        if ranked:
            item(pc, "L5", reason="similar", entry_candidates=ranked)
            claimed.update(ranked)
            for c in qcs:
                item(c, "L5", reason="passage_under_review")
        else:
            item(pc, "new")
            for c in qcs:
                item(c, "new")
    missing = sorted(i for i, e in data["entries"].items()
                     if e["status"] == "active" and e["presence"] == "present" and i not in claimed)
    _resolve_key_conflicts(reg, items, missing)
    chains = _chains(reg, items, missing)
    return _finish(reg, doc, doc_seq, items, missing, census_warnings, chains, supersedes)


def _l2(reg, g, pc, qcs, census_clean, gfp_count):
    """The nine conditions of §5.3. Returns the entries in candidate order, or None."""
    data = reg.data
    if data["source_kind"] != "docx" or not census_clean:                                       # 2, 6
        return None
    latest = reg.latest_accepted()
    if latest is None or latest["normalization"] != NORMALIZATION:                              # 3
        return None
    if gfp_count[g["group_fingerprint"]] != 1:                                                  # 9
        return None
    entries = []
    for c in [pc] + qcs:
        if parse_docx_key(c["item_key"])[1] != reg.source_id:                                   # 1
            return None
        e = _matches_entry(reg, c)                                                              # 4 + 7 (facts)
        if e is None or reg.open_proposals(e["item_id"]):                                       # 7
            return None
        last = reg.last_accepted_observation(e)
        if last is None or last["group_fingerprint"] != g["group_fingerprint"]:                 # 5
            return None
        entries.append(e)
    ep = entries[0]
    children = sorted(i for i, e in data["entries"].items() if e.get("parent_id") == ep["item_id"]
                      and e["status"] == "active" and e["presence"] == "present")
    if children != sorted(e["item_id"] for e in entries[1:]):                                   # 8
        return None
    return entries


def _questions(reg, g, ep, qcs, item, claimed, ranker):
    qs = [e for e in reg.data["entries"].values() if e.get("parent_id") == ep["item_id"] and e["status"] == "active"]
    for c in qcs:
        exact = [e for e in qs if e["content_fingerprint"] == c["content_fingerprint"] and e["item_id"] not in claimed]
        dup = sum(1 for x in qcs if x["content_fingerprint"] == c["content_fingerprint"]) > 1
        if len(exact) == 1 and not dup:
            e = exact[0]
            claimed.add(e["item_id"])
            if e.get("directive_class") != c["directive_class"]:
                item(c, "new_directive", reason=f"directive class changed (D-NEW-1); replaces {e['item_id']}",
                     entry_candidates=[e["item_id"]])
                claimed.discard(e["item_id"])                                        # the old entry goes missing
                continue
            prev = _last_obs(reg, e).get("answer_slot")
            if prev != c.get("answer_slot"):
                if _distinct(c):
                    item(c, "L4", item_id=e["item_id"])
                else:
                    item(c, "L5", reason="non_distinct_options", entry_candidates=[e["item_id"]])   # O-4
            else:
                item(c, "L3", item_id=e["item_id"])
            continue
        if exact or dup:
            item(c, "L5", reason="ambiguous", entry_candidates=[e["item_id"] for e in exact])
            claimed.update(e["item_id"] for e in exact)
            continue
        perm = [e for e in qs if e["item_id"] not in claimed
                and sorted(_texts(e)) == sorted(o["text_fp"] for o in c["options"])]
        if perm:
            reason = "option_reorder" if _distinct(c) else "non_distinct_options"                # O-3 / O-4
            item(c, "L5", reason=reason, entry_candidates=[e["item_id"] for e in perm])
            claimed.update(e["item_id"] for e in perm)
            continue
        same_pos = [e for e in qs if e["item_id"] not in claimed and
                    (e["item_key"] or e["key_history"][-1]["item_key"]).split("|")[-1] == c["item_key"].split("|")[-1]]
        ranked = same_pos or list(ranker(c, reg) if ranker else [])
        if ranked:
            ids = [e["item_id"] if isinstance(e, dict) else e for e in ranked]
            item(c, "L5", reason="changed", entry_candidates=ids)
            claimed.update(ids)
        else:
            item(c, "new")


def _demote(it: dict, items: list[dict]) -> None:
    """§3.3 step 1: keep the original classification in `demoted_from` (never overwritten), then demote."""
    c = it["candidate"]
    passage_id = None
    if c["kind"] == "reading_question":
        par = next((x for x in items if x["candidate"]["item_key"] == c["parent_key"]), None)
        if par is not None:
            passage_id = par["item_id"] or (par.get("demoted_from") or {}).get("item_id")
    it["demoted_from"] = {
        "level": it["level"], "item_id": it["item_id"], "reason": it["reason"],
        "replaces": list(it["entry_candidates"]) if it["level"] == "new_directive" else [],
        "evidence": {"content_fingerprint": c["content_fingerprint"], "group_fingerprint": c["group_fingerprint"],
                     "passage_item_id": passage_id, "option_fps": [o["text_fp"] for o in c.get("options", [])],
                     "answer_slot": c.get("answer_slot"),
                     "match": "exact_unique_in_passage" if it["level"] in ("L3", "L4") else "new"}}
    it.update(level="L5", reason="key_held", entry_candidates=[it["item_id"]] if it["item_id"] else [], item_id=None)


def _resolve_key_conflicts(reg, items, missing):
    """RV-03: a key held by an entry that keeps it in this plan (named by an L5 item of this plan) cannot be assigned;
    the candidate is demoted to L5 `key_held`, its original classification kept in `demoted_from`. Proposals of
    earlier plans are supersession targets and hold nothing in this plan (D-1). Repeats until stable."""
    while True:
        moving = {it["item_id"] for it in items if it["level"] in ("L0", "L1", "L2", "L3", "L4") and it["item_id"]}
        released = set(missing) | {c for it in items if it["level"] == "new_directive" for c in it["entry_candidates"]}
        changed = False
        for it in items:
            if it["level"] not in ("L3", "L4", "new", "new_directive"):
                continue
            holder = reg.owner(it["candidate"]["item_key"])
            if holder is None or holder == it["item_id"] or holder in moving or holder in released:
                continue
            _demote(it, items)
            changed = True
        if not changed:
            return


def _post_keys(reg, items, missing) -> dict:
    """key -> owner after the plan's confirmation (simulates apply_plan steps 1-2); new items as 'new:<key>'."""
    data = reg.data
    keys = dict(data["keys"])
    held: set = set()                                     # D-1: supersession targets hold no key in the plan
    release = set(missing) | {c for it in items if it["level"] == "new_directive" for c in it["entry_candidates"]}
    for iid in release:
        k = data["entries"][iid]["item_key"]
        if iid not in held and k is not None and keys.get(k) == iid:
            del keys[k]
    for it in items:
        if it["level"] in AUTO_LEVELS + ("L3", "L4"):
            k = data["entries"][it["item_id"]]["item_key"]
            if k is not None and k != it["candidate"]["item_key"] and keys.get(k) == it["item_id"]:
                del keys[k]
    for it in items:
        if it["level"] in AUTO_LEVELS + ("L3", "L4"):
            keys[it["candidate"]["item_key"]] = it["item_id"]
        elif it["level"] in ("new", "new_directive"):
            keys[it["candidate"]["item_key"]] = "new:" + it["candidate"]["item_key"]
    return keys


def _movable(item_or_proposal: dict) -> set:
    """Entries whose key the node's decision can move or release (§3.2)."""
    mv = set(item_or_proposal.get("entry_candidates") or [])
    d = item_or_proposal.get("demoted_from") or {}
    if d.get("item_id"):
        mv.add(d["item_id"])
    return mv


def chain_state_sha256(entries: dict, keys: dict, involved: list, key_set: list) -> str:
    """§3.5: the involved entries and the owner of every key of the chain (an owner outside the chain = 'external')."""
    inv = set(involved)
    return _sha({"entries": {i: entries.get(i) for i in sorted(inv)},
                 "keys": {k: (keys.get(k) if keys.get(k) in inv else ("external" if keys.get(k) else None))
                          for k in sorted(key_set)}})


def _scc_cyclic(nodes: list, edges: dict) -> bool:
    """Tarjan: True when a strongly connected component has more than one node."""
    index, low, stack, on, found = {}, {}, [], set(), [False]
    counter = [0]

    def visit(v):
        index[v] = low[v] = counter[0]
        counter[0] += 1
        stack.append(v)
        on.add(v)
        for w in sorted(edges.get(v, ())):
            if w not in index:
                visit(w)
                low[v] = min(low[v], low[w])
            elif w in on:
                low[v] = min(low[v], index[w])
        if low[v] == index[v]:
            comp = []
            while True:
                w = stack.pop()
                on.discard(w)
                comp.append(w)
                if w == v:
                    break
            if len(comp) > 1:
                found[0] = True

    for v in sorted(nodes):
        if v not in index:
            visit(v)
    return found[0]


def _chains(reg, items, missing) -> list[dict]:
    """§3.3 steps 2-4 as amended by D-1 and D-5: the waits-for graph over the plan's own L5 items (earlier proposals
    are supersession targets, never nodes); chains = weakly connected components with at least one edge (root-only
    chains included); cycles by Tarjan. Deterministic: nodes are candidate keys, sorted."""
    data = reg.data
    post = _post_keys(reg, items, missing)
    nodes = {}
    for it in items:
        if it["level"] == "L5":
            nodes[it["candidate"]["item_key"]] = {"target": it["candidate"]["item_key"], "movable": _movable(it),
                                                  "member": it["reason"] == "key_held"}
    edges: dict[str, set] = {}
    for x, nx in nodes.items():
        h = post.get(nx["target"])
        if h is None or h in nx["movable"]:
            continue
        for y, ny in nodes.items():
            if y != x and h in ny["movable"]:
                edges.setdefault(x, set()).add(y)
    parent = {v: v for v in nodes}

    def find(v):
        while parent[v] != v:
            parent[v] = parent[parent[v]]
            v = parent[v]
        return v
    for x, ys in edges.items():
        for y in ys:
            a, b = find(x), find(y)
            if a != b:
                parent[max(a, b)] = min(a, b)
    comps: dict[str, list] = {}
    for v in sorted(nodes):
        comps.setdefault(find(v), []).append(v)
    owner_key = {o: k for k, o in post.items()}
    out = []
    for comp in sorted(comps.values()):
        if not any(v in edges for v in comp):                       # D-5: at least one waits-for edge
            continue
        involved = sorted(set().union(*(nodes[v]["movable"] for v in comp)))
        key_set = sorted({owner_key[i] for i in involved if i in owner_key} | {nodes[v]["target"] for v in comp})
        sub = {v: edges.get(v, set()) & set(comp) for v in comp}
        out.append({"members": sorted(v for v in comp if nodes[v]["member"]),
                    "roots": sorted(v for v in comp if not nodes[v]["member"]),
                    "cyclic": _scc_cyclic(comp, sub), "involved": involved, "key_set": key_set,
                    "state_sha256": chain_state_sha256(data["entries"], post, involved, key_set)})
    return out


def _finish(reg, doc, doc_seq, items, missing, census_warnings, chains, supersedes) -> dict:
    """The plan body (spec rev. 3.2 §2.1), then plan_sha256 → plan_id → chain_id (D-6) in that order."""
    meta = {k: doc[k] for k in ("source_sha256", "normalization", "document_fingerprint", "paragraph_count",
                                "parser_version") if k in doc}
    sup_sha, sup_count = supersedes_values(supersedes)
    body = {"doc_seq": doc_seq, "document": meta, "registry_sha256": reg.sha256(), "items": items,
            "missing": missing, "census_warnings": census_warnings, "chains": list(chains),
            "supersedes": supersedes, "supersedes_sha256": sup_sha, "supersedes_count": sup_count}
    return finish_plan(copy.deepcopy(body))


# ------------------------------------------------------------------ plan application (pure)

def assign_ids(reg: DocxRegistry, plan: dict, reserved=()) -> dict:
    """New IDs for `new` / `new_directive` items, fixed before the decision line is written so a replay after a
    crash re-applies exactly the same IDs. They avoid the registry and the caller's reserved set (§2.1)."""
    taken: set[str] = set()
    out = {}
    for it in plan["items"]:
        if it["level"] in ("new", "new_directive"):
            c = it["candidate"]
            k = c["item_key"]
            out[k] = {"item_id": reg.new_id("rdp" if c["kind"] == "reading_passage" else "rdq", taken, reserved),
                      "option_ids": [reg.new_id("opt", taken, reserved) for _ in c.get("options", [])]}
    return out


def _observation(plan, c, run_id, now):
    return {"doc_seq": plan["doc_seq"], "item_key": c["item_key"], "anchor": c["anchor"],
            "content_fingerprint": c["content_fingerprint"], "group_fingerprint": c["group_fingerprint"],
            "directive_class": c.get("directive_class"), "answer_slot": c.get("answer_slot"), "run": run_id,
            "seen_at": now}


def _observe(e, obs):
    same = {k: v for k, v in obs.items() if k not in ("seen_at", "run")}
    if not any({k: v for k, v in o.items() if k not in ("seen_at", "run")} == same for o in e["observations"]):
        e["observations"].append(obs)


def _set_key(data, e, key, via, run_id):
    if e["item_key"] == key:
        return
    if e["item_key"] is not None and data["keys"].get(e["item_key"]) == e["item_id"]:
        del data["keys"][e["item_key"]]
    e["item_key"] = key
    data["keys"][key] = e["item_id"]
    e["key_history"].append({"item_key": key, "run": run_id, "via": via})


def _new_entry(c, ids, parent_id, obs, now, run_id, via, data=None):
    """A new entry with the pre-assigned IDs. Rule 6 (§6.3): the item ID must be free and no option ID may exist in
    the registry; a missing ID is never generated here (rule 2)."""
    if not isinstance(ids, dict) or not isinstance(ids.get("item_id"), str) or \
            len(ids.get("option_ids") or []) != len(c.get("options", [])):
        raise DocxIntegrityError("E-38", f"{c['item_key']}: no complete pre-assigned IDs; an ID is never generated "
                                         "in place of a missing one")
    if data is not None:
        used = registry_ids(data)
        if ids["item_id"] in data["entries"] or ids["item_id"] in used or set(ids["option_ids"]) & used:
            raise DocxIntegrityError("E-38", f"{c['item_key']}: a pre-assigned ID already exists in the registry; "
                                             "nothing is overwritten")
    e = {"item_id": ids["item_id"], "kind": c["kind"], "item_key": None,
         "key_history": [{"item_key": c["item_key"], "run": run_id, "via": via}], "parent_id": parent_id,
         "content_fingerprint": c["content_fingerprint"], "directive_class": c.get("directive_class"),
         "options": [{"slot": o["slot"], "option_id": oid, "text_fp": o["text_fp"], "status": "active"}
                     for o, oid in zip(c.get("options", []), ids["option_ids"])],
         "retired_option_ids": [], "anchor": c["anchor"], "observations": [obs], "presence": "present",
         "status": "active", "retired_reason": None, "created_at": now, "created_by": "s4-docx-2"}
    return e


def apply_plan(reg: DocxRegistry, plan: dict, *, decision_id: str | None, assigned: dict, run_id: str, now: str,
               automatic_only: bool = False, reserved=None) -> dict:
    """The registry document after applying a plan: supersession of its targets (D-1), then automatic items (L0-L2),
    bulk items (L3, L4, new, new_directive), missing entries (key released) and L5 proposals and chains. All key
    changes are applied together: keys are first released, then assigned (swaps and cycles are possible). The result
    is validated by the caller (DocxRegistry).

    Checks, in order, before anything is applied (spec rev. 3.2 §6.3, §7.4): A6 on the plan body (E-38); the plan's
    registry_sha256 is this registry (E-14); not decided yet; no automatic application with targets (E-36); the
    supersedes object against this registry (E-38); `assigned_ids` rules 1-5 against `reserved` (default: the
    registry's IDs) (E-38). Rule 6 is checked when each entry is created."""
    verify_plan(plan)                                                                           # A6 1-3, 5
    data = copy.deepcopy(reg.data)
    if plan["registry_sha256"] != reg.sha256():
        raise DocxIntegrityError("E-14", "plan was computed on another registry state (superseded)")  # A6 6
    if any(p["plan_id"] == plan["plan_id"] for p in data["plans"]):
        raise DocxRegistryError("plan already decided")
    if automatic_only and plan_has_targets(plan):
        raise DocxIntegrityError("E-36", "a plan with supersession targets is never applied automatically; the user "
                                         "must confirm it through the confirmation procedure")
    if automatic_only and any(it["level"] not in AUTO_LEVELS for it in plan["items"]) or \
            automatic_only and plan["missing"]:
        raise DocxRegistryError("plan has items that need the user's confirmation")
    check_supersedes_against(data, plan["supersedes"])
    check_assigned(assigned, required_for_plan(plan), registry_ids(data) if reserved is None else set(reserved))
    # 0. supersession (D-1, §10.4 step 2): before the plan's own effects, in the same registry change
    sup = plan["supersedes"]
    for p in data["proposals"]:
        if p["proposal_id"] in sup["proposals"]:
            p.update(status="superseded", decision=decision_id, superseded_by=plan["plan_id"])
    for c in data["chains"]:
        if c["chain_id"] in sup["chains"]:
            c.update(status="superseded", decision=decision_id, superseded_by=plan["plan_id"])
    doc = plan["document"]
    if plan["doc_seq"] == len(data["documents"]) + 1:
        data["documents"].append({"doc_seq": plan["doc_seq"], "source_sha256": doc["source_sha256"],
                                  "normalization": doc["normalization"],
                                  "document_fingerprint": doc["document_fingerprint"],
                                  "paragraph_count": doc.get("paragraph_count"),
                                  "parser_version": doc.get("parser_version"), "status": "observed",
                                  "first_run": run_id, "first_seen_at": now, "accepted_by_decision": None})
    via = f"plan:{plan['plan_id']}"
    E = data["entries"]
    # 1. release keys: missing entries (unless held by a proposal still open after supersession, i.e. none) and
    #    entries replaced under D-NEW-1
    held = {i for p in data["proposals"] if p["status"] in ("open", "deferred") for i in p.get("entry_candidates", [])}
    release = set(plan["missing"]) | {c for it in plan["items"] if it["level"] == "new_directive"
                                      for c in it["entry_candidates"]}
    for iid in sorted(release):
        e = E[iid]
        e["presence"] = "missing"
        if iid not in held and e["item_key"] is not None:
            data["keys"].pop(e["item_key"], None)
            e["item_key"] = None
        elif iid in held:
            e["presence"] = "present"                       # RV-03: held while its proposal is open
    # 2. detach every moving key, then assign
    moving = [it for it in plan["items"] if it["level"] in AUTO_LEVELS + ("L3", "L4")]
    for it in moving:
        e = E[it["item_id"]]
        if e["item_key"] is not None and e["item_key"] != it["candidate"]["item_key"]:
            data["keys"].pop(e["item_key"], None)
    key_to_id = {}
    for it in plan["items"]:
        c = it["candidate"]
        obs = _observation(plan, c, run_id, now)
        if it["level"] in AUTO_LEVELS + ("L3", "L4"):
            e = E[it["item_id"]]
            if e["item_key"] != c["item_key"]:
                e["item_key"] = None
                data["keys"][c["item_key"]] = e["item_id"]
                e["item_key"] = c["item_key"]
                e["key_history"].append({"item_key": c["item_key"], "run": run_id, "via": via})
            e["presence"] = "present"
            _observe(e, obs)
            key_to_id[c["item_key"]] = e["item_id"]
        elif it["level"] in ("new", "new_directive"):
            parent = None
            if c["kind"] == "reading_question":
                parent = key_to_id.get(c["parent_key"]) or data["keys"].get(c["parent_key"])
                if parent is None:
                    raise DocxRegistryError(f"{c['item_key']}: its passage has no entry in this plan")
            e = _new_entry(c, assigned[c["item_key"]], parent, obs, now, run_id, via, data)
            E[e["item_id"]] = e
            if data["keys"].get(c["item_key"]) not in (None, e["item_id"]):
                raise DocxRegistryError(f"key {c['item_key']} is still held (E-15)")
            data["keys"][c["item_key"]] = e["item_id"]
            e["item_key"] = c["item_key"]
            key_to_id[c["item_key"]] = e["item_id"]
        else:                                                    # L5 -> proposal
            pid = proposal_id_of(plan["plan_id"], c["item_key"])
            if not any(p["proposal_id"] == pid for p in data["proposals"]):
                prop = {"proposal_id": pid, "plan_id": plan["plan_id"], "doc_seq": plan["doc_seq"],
                        "candidate": c, "reason": it["reason"], "entry_candidates": it["entry_candidates"],
                        "status": "open", "decision": None}
                if it.get("demoted_from") is not None:
                    prop["demoted_from"] = it["demoted_from"]
                data["proposals"].append(prop)
    # 3. key chains (§3.3 step 5): link the plan's own proposals; keys are not moved here
    for ch in plan.get("chains", []):
        pids = []
        for v in ch["members"] + ch["roots"]:
            pid = proposal_id_of(plan["plan_id"], v)
            p = next((x for x in data["proposals"] if x["proposal_id"] == pid), None)
            if p is None:
                raise DocxIntegrityError("E-38", f"chain node {v} is not an L5 item of the plan")
            if p.get("chain_id") not in (None, ch["chain_id"]):
                raise DocxRegistryError(f"proposal {pid} already belongs to key chain {p['chain_id']} (E-32)")
            p["chain_id"] = ch["chain_id"]
            pids.append(pid)
        if not any(x["chain_id"] == ch["chain_id"] for x in data["chains"]):
            data["chains"].append({"chain_id": ch["chain_id"], "plan_id": plan["plan_id"], "members": ch["members"],
                                   "roots": ch["roots"], "proposals": sorted(pids), "cyclic": ch["cyclic"],
                                   "involved": ch["involved"], "key_set": ch["key_set"],
                                   "state_sha256": ch["state_sha256"], "status": "open", "decision": None,
                                   "decisions": None})
    if not automatic_only:
        data["plans"].append({"plan_id": plan["plan_id"], "plan_sha256": plan["plan_sha256"],
                              "doc_seq": plan["doc_seq"], "status": "confirmed", "decision": decision_id,
                              "supersedes": copy.deepcopy(sup), "supersedes_sha256": plan["supersedes_sha256"],
                              "supersedes_count": plan["supersedes_count"]})
    return data


def reject_plan(reg: DocxRegistry, plan: dict, *, decision_id: str) -> dict:
    """Rejection supersedes nothing (§10.4): the targets keep their status."""
    data = copy.deepcopy(reg.data)
    if any(p["plan_id"] == plan["plan_id"] for p in data["plans"]):
        raise DocxRegistryError("plan already decided")
    data["plans"].append({"plan_id": plan["plan_id"], "plan_sha256": plan["plan_sha256"], "doc_seq": plan["doc_seq"],
                          "status": "rejected", "decision": decision_id})
    return data


# ------------------------------------------------------------------ individual decisions (L5)

def decide_proposal(reg: DocxRegistry, proposal_id: str, decision: str, *, decision_id: str, run_id: str, now: str,
                    entry_id: str | None = None, option_identity: str | None = None,
                    new_ids: dict | None = None) -> tuple[dict, dict]:
    """Apply a user decision to an L5 proposal. Returns (new registry data, facts for the decision lines):
    - same_item: entry_id must be one of the proposal's entry candidates. Refused across a directive-class change
      (D-NEW-1). Option reorder (O-3) needs option_identity='confirmed' (IDs follow their texts); otherwise refused.
      Changed option texts get new option IDs and the old ones are retired (O-2); unchanged slots keep theirs (O-1).
    - different_item: new IDs (`new_ids`, fixed by the caller before logging). With option_identity='rejected' this
      is the O-3 rejection.
    - defer: the proposal stays open (deferred)."""
    data = copy.deepcopy(reg.data)
    p = next((x for x in data["proposals"] if x["proposal_id"] == proposal_id), None)
    if p is None:
        raise DocxRegistryError(f"no proposal {proposal_id}")
    if p["status"] == "superseded":
        raise DocxIntegrityError("E-37", f"proposal {proposal_id} was superseded by plan {p.get('superseded_by')}; "
                                         "decide in that plan")
    if p["status"] not in ("open", "deferred"):
        raise DocxRegistryError(f"proposal {proposal_id} is already decided")
    c = p["candidate"]
    E = data["entries"]
    obs = {"doc_seq": p["doc_seq"], "item_key": c["item_key"], "anchor": c["anchor"],
           "content_fingerprint": c["content_fingerprint"], "group_fingerprint": c["group_fingerprint"],
           "directive_class": c.get("directive_class"), "answer_slot": c.get("answer_slot"), "run": run_id,
           "seen_at": now}
    facts = {"proposal_id": proposal_id, "candidate_key": c["item_key"]}
    if decision == "defer":
        if not p["entry_candidates"]:
            raise DocxRegistryError("nothing to defer to: the proposal has no entry candidate (DL-2 needs an item)")
        p["status"] = "deferred"
        p["decision"] = decision_id                   # recovery compares it: a deferral is applied once
        facts.update(item_id=p["entry_candidates"][0], kind="identity_deferred")
        return data, facts
    holder = data["keys"].get(c["item_key"])
    if decision == "same_item":
        if entry_id not in p["entry_candidates"]:
            raise DocxRegistryError("same_item needs one of the proposal's entry candidates")
        e = E[entry_id]
        if e["status"] != "active":
            raise DocxRegistryError("retired IDs are never revived")
        if e["kind"] != c["kind"]:
            raise DocxRegistryError("same_item needs the same kind")
        if c["kind"] == "reading_question" and e.get("directive_class") != c.get("directive_class"):
            raise DocxRegistryError("directive class changed: a new item ID is required (D-NEW-1)")
        if holder not in (None, entry_id):
            raise DocxRegistryError(f"key {c['item_key']} is held by another entry (E-15)")
        new_opts, retired, opt_line = [], [], None
        old = {o["slot"]: o for o in e.get("options", [])}
        cand_fps = [o["text_fp"] for o in c.get("options", [])]
        if p["reason"] == "option_reorder":
            if option_identity != "confirmed":
                raise DocxRegistryError("option order changed: an explicit option identity decision is required (O-3)")
            by_fp = {o["text_fp"]: o for o in e["options"] if o["status"] == "active"}
            if len(by_fp) != len(e["options"]) or sorted(by_fp) != sorted(cand_fps):
                raise DocxRegistryError("option identity by text needs distinct, identical option texts (O-3/O-4)")
            new_opts = [{"slot": s, "option_id": by_fp[fp]["option_id"], "text_fp": fp, "status": "active"}
                        for s, fp in enumerate(cand_fps, start=1)]
            opt_line = "option_identity_confirmed"
        else:
            ids = iter((new_ids or {}).get("option_ids", []))
            used = registry_ids(data)
            for s, fp in enumerate(cand_fps, start=1):
                o = old.get(s)
                if o is not None and o["text_fp"] == fp and o["status"] == "active":
                    new_opts.append(dict(o))                                                   # O-1
                else:
                    oid = next(ids, None)
                    if oid is None:
                        raise DocxIntegrityError("E-38", f"{proposal_id}: no pre-assigned option ID for slot {s}; "
                                                         "an ID is never generated in place of a missing one")
                    if oid in used:
                        raise DocxIntegrityError("E-38", f"{proposal_id}: option ID {oid} already exists")
                    new_opts.append({"slot": s, "option_id": oid, "text_fp": fp, "status": "active"})      # O-2
            kept = {o["option_id"] for o in new_opts}
            retired = [{"option_id": o["option_id"], "text_fp": o["text_fp"], "reason": "text changed (O-2)"}
                       for o in e.get("options", []) if o["option_id"] not in kept]
        e["options"] = new_opts
        e["retired_option_ids"] = e.get("retired_option_ids", []) + retired
        e["content_fingerprint"] = c["content_fingerprint"]
        e["directive_class"] = c.get("directive_class")
        e["presence"] = "present"
        if e["item_key"] != c["item_key"]:
            if e["item_key"] is not None:
                data["keys"].pop(e["item_key"], None)
            e["item_key"] = c["item_key"]
            data["keys"][c["item_key"]] = entry_id
            e["key_history"].append({"item_key": c["item_key"], "run": run_id, "via": decision_id})
        _observe(e, obs)
        facts.update(item_id=entry_id, kind="identity_same_item", option_line=opt_line)
    elif decision == "different_item":
        if holder is not None and holder not in p["entry_candidates"]:
            raise DocxRegistryError(f"key {c['item_key']} is held by another entry (E-15)")
        if holder is not None:                                        # the candidate entry gives up the key
            data["keys"].pop(c["item_key"], None)
            E[holder]["item_key"] = None
            E[holder]["presence"] = "missing"
        parent = None
        if c["kind"] == "reading_question":
            parent = data["keys"].get(c["parent_key"])
            if parent is None:
                raise DocxRegistryError("the question's passage has no current entry; decide the passage first")
        e = _new_entry(c, new_ids, parent, obs, now, run_id, decision_id, data)
        E[e["item_id"]] = e
        e["item_key"] = c["item_key"]
        data["keys"][c["item_key"]] = e["item_id"]
        facts.update(item_id=e["item_id"], kind="identity_different_item",
                     option_line="option_identity_rejected" if option_identity == "rejected" else None)
    else:
        raise DocxRegistryError(f"unknown decision {decision!r}")
    p["status"] = "decided"
    p["decision"] = decision_id
    return data, facts


# ------------------------------------------------------------------ key chains (REGISTRY_V2_RISK_REMEDIATION.md §3)

def _unchecked(data: dict) -> DocxRegistry:
    """A registry view over an intermediate document (keys detached) that is never validated or written."""
    r = DocxRegistry.__new__(DocxRegistry)
    r.data = data
    return r


def decide_chain(reg: DocxRegistry, chain_id: str, decisions: dict, *, decision_id: str, run_id: str, now: str,
                 assigned_ids: dict | None = None, reserved=None) -> tuple[dict, list[dict]]:
    """Decide or defer a whole key chain atomically (§3.4-§3.8). Pure: returns (new registry document, facts).

    `decisions` names every proposal of the chain: {proposal_id: {"decision": "same_item" | "different_item" |
    "defer", "entry_id": … | None, "option_identity": … | None}}. Any `defer` defers the whole chain. Otherwise:
    roots follow the individual rules (D-NEW-1, O-1…O-5); a demoted (key_held) member is linked only to its
    `demoted_from.item_id` after its exact-match evidence is re-checked, or becomes a new item. All keys of the chain
    are detached first and then assigned in key order (passages first), so cycles resolve. Any rule or bijection
    failure refuses the whole chain (E-15); a chain whose entries or keys changed since the plan is superseded
    (E-33). `assigned_ids` fixes every new item and option ID per proposal so a replay is exact."""
    data0 = reg.data
    ch = next((c for c in data0["chains"] if c["chain_id"] == chain_id), None)
    if ch is None:
        raise DocxIntegrityError("E-38", f"no key chain {chain_id}")
    if ch["status"] == "superseded":
        raise DocxIntegrityError("E-37", f"key chain {chain_id} was superseded by plan {ch.get('superseded_by')}; "
                                         "decide in that plan")
    if ch["status"] not in ("open", "deferred"):
        raise DocxRegistryError(f"key chain {chain_id} is already decided")
    verify_chain_record(data0, ch)                                                         # E items 2-3 (E-38)
    if chain_state_sha256(data0["entries"], data0["keys"], ch["involved"], ch["key_set"]) != ch["state_sha256"]:
        raise DocxIntegrityError("E-33", f"key chain {chain_id}: its entries or keys changed since the plan; "
                                         "recompute and confirm a new plan, which supersedes the chain")
    props = {p["proposal_id"]: p for p in data0["proposals"] if p["proposal_id"] in ch["proposals"]}
    if set(decisions) != set(props):
        raise DocxIntegrityError("E-38", "a chain decision must name every proposal of the chain, and only those")
    data = copy.deepcopy(data0)
    if any(d.get("decision") == "defer" for d in decisions.values()):                      # §3.8
        c = next(x for x in data["chains"] if x["chain_id"] == chain_id)
        c.update(status="deferred", decision=decision_id)
        for p in data["proposals"]:
            if p["proposal_id"] in props:
                p.update(status="deferred", decision=decision_id)
        return data, [{"kind": "chain_deferred"}]
    E = data["entries"]
    # rules 1-5 on the pre-assigned IDs (E-38): never a generated ID in place of a missing one
    check_assigned(assigned_ids, required_for_chain(data0, ch), registry_ids(data0) if reserved is None
                   else set(reserved))
    # pre-checks of the demoted members (§3.5 items 3-4)
    for pid, p in props.items():
        d = decisions[pid]
        if d.get("decision") not in ("same_item", "different_item"):
            raise DocxRegistryError(f"{pid}: unknown decision {d.get('decision')!r}")
        if p["reason"] != "key_held":
            continue
        df = p.get("demoted_from")
        if not isinstance(df, dict) or not isinstance(df.get("evidence"), dict):
            raise DocxRegistryError(f"{pid}: demoted_from is missing; refusing (§3.3)")
        if d["decision"] == "same_item":
            if df.get("level") not in ("L3", "L4") or not df.get("item_id") or \
                    df["evidence"].get("match") != "exact_unique_in_passage":
                raise DocxRegistryError(f"{pid}: a demoted member without an exact original match cannot be linked")
            if d.get("entry_id") != df["item_id"]:
                raise DocxRegistryError(f"{pid}: a demoted member is linked only to its original exact match "
                                        f"{df['item_id']}")
            e = E.get(df["item_id"])
            ev = df["evidence"]
            if e is None or e["status"] != "active" or e["kind"] != p["candidate"]["kind"] or \
                    e.get("directive_class") != p["candidate"].get("directive_class") or \
                    e["content_fingerprint"] != ev["content_fingerprint"] or _texts(e) != ev["option_fps"]:
                raise DocxRegistryError(f"{pid}: the original exact match no longer holds; refusing")
    # §3.6 steps 1-2: detach every key of the chain (never a key owned outside it)
    involved = set(ch["involved"])
    orig_key = {i: E[i]["item_key"] for i in involved}
    for k in ch["key_set"]:
        o = data["keys"].get(k)
        if o is None:
            continue
        if o not in involved:
            raise DocxRegistryError(f"key {k} of the chain is held outside it by {o} (E-15)")
        del data["keys"][k]
        E[o]["item_key"] = None
    # steps 3-4: roots and members in key order (passages before questions)
    facts, to_missing = [], set()
    for pid in sorted(props, key=lambda x: props[x]["candidate"]["item_key"]):
        p, d = props[pid], decisions[pid]
        data, f = decide_proposal(_unchecked(data), pid, d["decision"], decision_id=decision_id, run_id=run_id,
                                  now=now, entry_id=d.get("entry_id"), option_identity=d.get("option_identity"),
                                  new_ids=assigned_ids[pid])
        E = data["entries"]
        f["proposal_id"] = pid
        facts.append(f)
        if d["decision"] == "different_item":
            if p["reason"] == "key_held":
                to_missing |= {p["demoted_from"]["item_id"]} - {None}
            else:
                to_missing |= set(p["entry_candidates"])
    # step 5: old entries of different_item decisions go missing; untouched entries get their own key back
    for iid in sorted(to_missing):
        if E[iid]["item_key"] is None:
            E[iid]["presence"] = "missing"
    for iid in sorted(involved):
        e = E[iid]
        if e["status"] == "active" and e["presence"] == "present" and e["item_key"] is None:
            k = orig_key.get(iid)
            if k is not None and k not in data["keys"]:
                data["keys"][k] = iid
                e["item_key"] = k
            else:
                e["presence"] = "missing"
    # verify: every target key once, to its decided entry; a key of the chain left free belongs to an entry that
    # moved to another key or is now missing (never a present entry without a key)
    for f in facts:
        k = props[f["proposal_id"]]["candidate"]["item_key"]
        if data["keys"].get(k) != f["item_id"]:
            raise DocxRegistryError(f"key {k} did not go to its decided entry (E-15)")
    for k in ch["key_set"]:
        if k not in data["keys"]:
            before = data0["keys"].get(k)
            if before is not None and E[before]["presence"] != "missing" and E[before]["item_key"] is None:
                raise DocxRegistryError(f"key {k} released while its owner stays present without a key (E-15)")
    if len(set(data["keys"].values())) != len(data["keys"]):
        raise DocxRegistryError("an entry holds two keys after the chain decision (E-15)")
    c = next(x for x in data["chains"] if x["chain_id"] == chain_id)
    c.update(status="decided", decision=decision_id, decisions=decisions)
    return data, facts
