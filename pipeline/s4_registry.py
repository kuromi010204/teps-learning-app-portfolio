"""S4/S5 identity: random IDs, `item_key`, content fingerprints and the ID registry (spec rev5.2 §4.1-4.5).

The registry (`ingest/s4/<source_id>/id_registry.json`, schema `teps-s4-id-registry/1`) is the only
place where an item's random IDs are assigned. This module is pure: it changes an in-memory registry
and returns what happened. Locking, atomic writes and decision-log lines are the caller's job
(`pipeline.s4_staging.S4Workspace`), so a registry change and its log line are written under one lock.

Rules implemented here:
- IDs: prefix + 26 random Crockford base32 characters (`secrets`), never time-ordered, never reused (§4.1);
- `item_key` grammar of §4.2 (`parse_item_key`); no file hash in a key;
- option identity by slot, with `rel_bbox` (anchor) and `text_fp`; labels are never part of the registry;
- automatic reuse only under all six conditions of §4.5 (anchor: identical, until OI-N1 is decided);
  otherwise an identity proposal (the item becomes a draft `identity_review`) for the user to decide;
- no automatic reuse across file versions (condition 2);
- entries are never deleted: `retired` with a reason; retired IDs are never revived;
- aliases map an old key to the current key of the same entry (promotion, `same item` at a new key).
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import secrets
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

__all__ = [
    "Candidate", "IdentityDecisionError", "REGISTRY_SCHEMA", "Registry", "RegistryError", "Resolution",
    "check_registry", "content_fingerprint", "item_content_fingerprint", "make_item_key", "norm_text",
    "parse_item_key", "random_id", "registry_path", "text_fp", "validate_source_id",
]

REGISTRY_SCHEMA = "teps-s4-id-registry/1"
CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
RANDOM_ID = re.compile(r"^(rdp|rdq|vcq|opt|dec|cor|s4run)_[0-9A-HJKMNP-TV-Z]{26}$")
ID_PREFIX = {"vocabulary_question": "vcq", "reading_question": "rdq", "reading_passage": "rdp"}
ID_FIELD = {"vocabulary_question": "question_id", "reading_question": "question_id", "reading_passage": "passage_id"}
KIND_CODE = {"vocabulary_question": "vq", "reading_question": "rq", "reading_passage": "rp"}
SOURCE_ID = re.compile(r"^src_[a-z0-9][a-z0-9_]*$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")
LOCATORS = {
    "vq": re.compile(r"^p\d{3,}\|[LR]\|n\d{2,}$"),                  # page | column | printed number
    "rq": re.compile(r"^(?:s\d{2,}|p\d{3,})\|n\d{2,}$"),            # set (or page until set detection) | number
    "rp": re.compile(r"^(?:s\d{2,}|p\d{3,})\|q\d{2,}-\d{2,}$"),     # set (or page) | first-last question numbers
    "dr": re.compile(r"^p\d{3,}\|[LR]\|seg\d{2,}$"),                # page | column | segment ordinal
}
LEGACY_KEY = re.compile(r"^legacy:(rdp|rdq|vcq)_[0-9A-HJKMNP-TV-Z]{26}$")
CONDITIONS = ("source_id", "source_sha256", "item_key", "content_fingerprint", "slots", "unique")


class RegistryError(ValueError):
    """The registry document or a requested change violates a registry rule."""


class IdentityDecisionError(RegistryError):
    """A user identity decision cannot be applied (unknown proposal, occupied key, ...)."""


# ------------------------------------------------------------------ ids, keys, fingerprints

def random_id(prefix: str, taken: Iterable[str] = ()) -> str:
    """prefix + '_' + 26 random Crockford base32 characters; retries on the (astronomically
    unlikely) collision with an id in `taken`."""
    if not RANDOM_ID.match(f"{prefix}_{'0' * 26}"):
        raise ValueError(f"unknown id prefix {prefix!r}")
    taken = set(taken)
    while True:
        new = f"{prefix}_" + "".join(secrets.choice(CROCKFORD) for _ in range(26))
        if new not in taken:
            return new


def validate_source_id(source_id: str) -> str:
    if not isinstance(source_id, str) or not SOURCE_ID.match(source_id):
        raise RegistryError(f"invalid source_id {source_id!r} (expected src_[a-z0-9_]+)")
    return source_id


def make_item_key(kind_code: str, source_id: str, locator: str) -> str:
    key = f"k2|{kind_code}|{source_id}|{locator}"
    parse_item_key(key)
    return key


def parse_item_key(key: str) -> tuple[str, str | None, str]:
    """('legacy', None, <id>) for migrated 2.1 records, else (kind_code, source_id, locator)."""
    if not isinstance(key, str):
        raise RegistryError(f"item_key must be a string, got {key!r}")
    if key.startswith("legacy:"):
        if not LEGACY_KEY.match(key):
            raise RegistryError(f"malformed legacy item_key {key!r}")
        return "legacy", None, key[len("legacy:"):]
    parts = key.split("|", 3)
    if len(parts) != 4 or parts[0] != "k2" or parts[1] not in LOCATORS:
        raise RegistryError(f"malformed item_key {key!r} (expected k2|vq/rq/rp/dr|source_id|locator)")
    validate_source_id(parts[2])
    if not LOCATORS[parts[1]].match(parts[3]):
        raise RegistryError(f"malformed {parts[1]} locator {parts[3]!r} in item_key {key!r}")
    return parts[1], parts[2], parts[3]


def norm_text(s: str) -> str:
    """NFC, case-folded, whitespace collapsed (§4.4 text_fp normalisation)."""
    return " ".join(unicodedata.normalize("NFC", s).casefold().split())


def _sha(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
                          .encode("utf-8")).hexdigest()


def text_fp(option_text: str) -> str:
    """Option text fingerprint. The label is not part of the option text in records, so nothing is removed."""
    return hashlib.sha256(norm_text(option_text).encode("utf-8")).hexdigest()


def content_fingerprint(kind: str, body, option_texts: list[str]) -> str:
    """SHA-256 of the normalised context/stem (or passage title+text) and option texts in slot order,
    labels excluded (§4.4). `body` is a string or a JSON structure of strings."""
    def norm(v):
        if isinstance(v, str):
            return norm_text(v)
        if isinstance(v, list):
            return [norm(x) for x in v]
        if isinstance(v, dict):
            return {k: norm(x) for k, x in v.items()}
        return v
    return _sha({"kind": kind, "body": norm(body), "options": [norm_text(t) for t in option_texts]})


def item_content_fingerprint(item: dict) -> str:
    kind = item.get("kind")
    opts = [o.get("text", "") for o in item.get("options", [])]
    if kind == "vocabulary_question":
        ctx = item.get("context", {})
        body = ctx.get("text") if ctx.get("format") == "sentence" else \
            [[t.get("speaker"), t.get("text")] for t in ctx.get("turns", [])]
    elif kind == "reading_question":
        body = item.get("stem", "")
    elif kind == "reading_passage":
        body = {"title": item.get("title") or "", "text": item.get("text", "")}
        opts = []
    else:
        raise RegistryError(f"no content fingerprint for kind {kind!r}")
    return content_fingerprint(kind, body, opts)


def registry_path(data_dir: str | Path, source_id: str) -> Path:
    return Path(data_dir) / "ingest" / "s4" / validate_source_id(source_id) / "id_registry.json"


# ------------------------------------------------------------------ candidates and results

@dataclass(frozen=True)
class Candidate:
    """One item observed by S4 in one run. `options`: [{slot, rel_bbox, text_fp}] in slot order."""
    item_key: str
    kind: str                       # vocabulary_question | reading_question | reading_passage
    source_sha256: str
    page: int
    region_bbox: tuple
    content_fingerprint: str
    options: tuple = ()
    draft_item_key: str | None = None   # k2|dr|... used if the candidate must become a draft

    def __post_init__(self):
        code, _, _ = parse_item_key(self.item_key)
        if code in ("legacy", "dr") or code != KIND_CODE.get(self.kind):
            raise RegistryError(f"candidate key {self.item_key!r} does not fit kind {self.kind!r}")
        if not SHA256.match(self.source_sha256):
            raise RegistryError("candidate source_sha256 must be 64 lowercase hex characters")
        if self.draft_item_key is not None and parse_item_key(self.draft_item_key)[0] != "dr":
            raise RegistryError("draft_item_key must be a k2|dr|... key")
        slots = [o["slot"] for o in self.options]
        if slots != list(range(1, len(slots) + 1)):
            raise RegistryError(f"candidate option slots must be 1..n in order, got {slots}")
        if self.kind == "reading_passage" and self.options:
            raise RegistryError("a reading passage has no options")


@dataclass
class Resolution:
    item_key: str
    outcome: str                                    # new | reused | identity_review | duplicate_key
    ids: dict | None = None                         # {"item_id", "option_ids": [...]} when new/reused
    unmet_conditions: list = field(default_factory=list)
    proposal: int | None = None                     # index into registry["proposals"]


# ------------------------------------------------------------------ the registry

class Registry:
    def __init__(self, data: dict):
        errs = check_registry(data)
        if errs:
            raise RegistryError("invalid ID registry: " + "; ".join(errs))
        self.data = data

    @classmethod
    def new(cls, source_id: str) -> "Registry":
        return cls({"schema": REGISTRY_SCHEMA, "source_id": validate_source_id(source_id),
                    "entries": {}, "aliases": {}, "proposals": []})

    @classmethod
    def from_bytes(cls, raw: bytes, source_id: str) -> "Registry":
        data = json.loads(raw.decode("utf-8"))
        if data.get("source_id") != source_id:
            raise RegistryError(f"registry belongs to {data.get('source_id')!r}, not {source_id!r}")
        return cls(data)

    def to_bytes(self) -> bytes:
        errs = check_registry(self.data)
        if errs:                                                    # never write an invalid registry
            raise RegistryError("refusing to serialise an invalid registry: " + "; ".join(errs))
        return (json.dumps(self.data, sort_keys=True, ensure_ascii=False, indent=1) + "\n").encode("utf-8")

    # -------------------------------------------------------------- lookups

    @property
    def source_id(self) -> str:
        return self.data["source_id"]

    def canonical_key(self, key: str) -> str:
        seen = set()
        while key in self.data["aliases"]:
            if key in seen:
                raise RegistryError(f"alias cycle at {key!r}")
            seen.add(key)
            key = self.data["aliases"][key]
        return key

    def entry(self, key: str) -> dict | None:
        return self.data["entries"].get(self.canonical_key(key))

    def all_ids(self) -> set[str]:
        ids = set()
        for e in self.data["entries"].values():
            ids.add(e[ID_FIELD[e["kind"]]])
            ids.update(o["option_id"] for o in e.get("options", []))
        return ids

    def open_proposals(self, key: str | None = None) -> list[int]:
        return [i for i, p in enumerate(self.data["proposals"])
                if (p["decision"] is None or p["decision"]["decision"] == "defer")
                and (key is None or p["candidate"] == key)]

    # -------------------------------------------------------------- resolution (§4.5)

    def resolve_run(self, candidates: list[Candidate], *, run_id: str, now: str) -> list[Resolution]:
        """Resolve all candidates of one run. Two candidates with the same key are both drafts
        (`duplicate_key`, §4.2) and change nothing in the registry."""
        if not RANDOM_ID.match(run_id) or not run_id.startswith("s4run_"):
            raise RegistryError(f"invalid run id {run_id!r}")
        counts: dict[str, int] = {}
        for c in candidates:
            if c.source_sha256 is None:
                raise RegistryError("candidate without source_sha256")
            counts[c.item_key] = counts.get(c.item_key, 0) + 1
        out = []
        for c in candidates:
            if counts[c.item_key] > 1:
                out.append(Resolution(c.item_key, "duplicate_key"))
            else:
                out.append(self._resolve_one(c, run_id, now))
        return out

    def _unmet(self, key: str, e: dict, c: Candidate) -> list[str]:
        unmet = []
        # 1. same source_id: one registry per source_id, so always satisfied here
        if not any(o["source_sha256"] == c.source_sha256 for o in e["observations"]):
            unmet.append("source_sha256")                                          # 2.
        if key != self.canonical_key(c.item_key):
            unmet.append("item_key")                                               # 3.
        if e["content_fingerprint"] != c.content_fingerprint:
            unmet.append("content_fingerprint")                                    # 4.
        eo = e.get("options", [])
        if len(eo) != len(c.options) or any(                                       # 5. identical anchor (OI-N1)
                a["text_fp"] != b["text_fp"] or list(a["rel_bbox"]) != list(b["rel_bbox"])
                for a, b in zip(eo, c.options)):
            unmet.append("slots")
        if e["kind"] != c.kind:
            unmet.append("kind")
        if e["status"] != "active":
            unmet.append("status")                     # retired IDs are never revived automatically
        return unmet

    def _resolve_one(self, c: Candidate, run_id: str, now: str) -> Resolution:
        pending = self.open_proposals(c.item_key)
        if pending:
            # §4.5: an open or deferred identity question keeps this one item a draft (identity_review)
            # until the user decides. The existing proposal is returned unchanged: no second proposal, no
            # new observation, no automatic decision; every other candidate of the run is resolved normally.
            p = self.data["proposals"][pending[0]]
            return Resolution(c.item_key, "identity_review", unmet_conditions=list(p["unmet_conditions"]),
                              proposal=pending[0])
        key = self.canonical_key(c.item_key)
        cands: dict[str, list[str]] = {}
        if key in self.data["entries"]:
            cands[key] = self._unmet(key, self.data["entries"][key], c)
        for k, e in self.data["entries"].items():                  # same content under another key
            if k != key and e["content_fingerprint"] == c.content_fingerprint:
                cands[k] = self._unmet(k, e, c)
        if not cands:
            return Resolution(c.item_key, "new", ids=self._create(key, c, run_id, now))
        satisfied = [k for k, u in cands.items() if not u]
        if len(satisfied) == 1:                                                     # 6.
            e = self.data["entries"][satisfied[0]]
            self._observe(e, c, run_id, now)
            return Resolution(c.item_key, "reused", ids=self._ids(e))
        unmet = ["unique"] if len(satisfied) > 1 else sorted({u for us in cands.values() for u in us})
        self.data["proposals"].append({
            "candidate": c.item_key, "unmet_conditions": unmet,
            "evidence": {"candidates": [{"item_key": k, "unmet": u} for k, u in sorted(cands.items())],
                         "observed": self._observation(c, run_id, now),
                         "options": [dict(o) for o in c.options], "kind": c.kind},
            "decision": None, "run": run_id, "created_at": now})
        return Resolution(c.item_key, "identity_review", unmet_conditions=unmet,
                          proposal=len(self.data["proposals"]) - 1)

    # -------------------------------------------------------------- changes

    @staticmethod
    def _observation(c: Candidate, run_id: str, now: str) -> dict:
        return {"source_sha256": c.source_sha256, "item_key": c.item_key, "page": c.page,
                "region_bbox": list(c.region_bbox), "content_fingerprint": c.content_fingerprint,
                "run": run_id, "seen_at": now}

    def _observe(self, e: dict, c: Candidate, run_id: str, now: str) -> None:
        obs = self._observation(c, run_id, now)
        same = {k: v for k, v in obs.items() if k != "seen_at"}
        if not any({k: v for k, v in o.items() if k != "seen_at"} == same for o in e["observations"]):
            e["observations"].append(obs)              # idempotent within a run

    def _ids(self, e: dict) -> dict:
        return {"item_id": e[ID_FIELD[e["kind"]]], "option_ids": [o["option_id"] for o in e.get("options", [])]}

    def _create(self, key: str, c: Candidate, run_id: str, now: str) -> dict:
        if key in self.data["entries"]:
            raise RegistryError(f"key {key!r} already has an entry")
        taken = self.all_ids()
        item_id = random_id(ID_PREFIX[c.kind], taken)
        taken.add(item_id)
        options = []
        for o in c.options:
            oid = random_id("opt", taken)
            taken.add(oid)
            options.append({"slot": o["slot"], "option_id": oid, "rel_bbox": list(o["rel_bbox"]),
                            "text_fp": o["text_fp"], "status": "active"})
        e = {"kind": c.kind, ID_FIELD[c.kind]: item_id, "content_fingerprint": c.content_fingerprint,
             "observations": [self._observation(c, run_id, now)], "created_at": now, "created_by": "s4-1",
             "status": "active", "retired_reason": None}
        if c.kind != "reading_passage":
            e["options"] = options
        self.data["entries"][key] = e
        return self._ids(e)

    def register_draft(self, c: Candidate, *, run_id: str, now: str) -> dict:
        """A candidate that becomes a draft (e.g. `duplicate_key`) gets an entry under its `dr` key with
        slot IDs (§4.4), so promotion can keep the IDs. Re-runs with the same dr key reuse the entry only
        under the same six conditions; otherwise an identity proposal is returned instead (ids = None)."""
        if c.draft_item_key is None:
            raise RegistryError(f"{c.item_key}: candidate has no draft_item_key")
        d = Candidate(item_key=c.item_key, kind=c.kind, source_sha256=c.source_sha256, page=c.page,
                      region_bbox=c.region_bbox, content_fingerprint=c.content_fingerprint,
                      options=c.options)
        dkey = c.draft_item_key
        if dkey in self.data["entries"]:
            e = self.data["entries"][dkey]
            unmet = [u for u in self._unmet(dkey, e, d) if u != "item_key"]
            if unmet:
                raise RegistryError(f"{dkey}: draft entry exists with different content ({', '.join(unmet)})")
            self._observe(e, d, run_id, now)
            return self._ids(e)
        return self._create(dkey, d, run_id, now)

    def retire(self, key: str, reason: str) -> None:
        e = self.entry(key)
        if e is None:
            raise RegistryError(f"no entry for {key!r}")
        if not reason:
            raise RegistryError("a retirement needs a reason")
        e["status"] = "retired"
        e["retired_reason"] = reason
        for o in e.get("options", []):
            o["status"] = "retired"

    def rekey(self, old_key: str, new_key: str) -> None:
        """Move an entry to its current key and alias the old key to it; IDs are kept."""
        old = self.canonical_key(old_key)
        if old not in self.data["entries"]:
            raise IdentityDecisionError(f"no entry for {old_key!r}")
        parse_item_key(new_key)
        if new_key in self.data["entries"] or new_key in self.data["aliases"]:
            raise IdentityDecisionError(f"key {new_key!r} is already in use")
        self.data["entries"][new_key] = self.data["entries"].pop(old)
        for k, v in self.data["aliases"].items():
            if v == old:
                self.data["aliases"][k] = new_key
        self.data["aliases"][old] = new_key

    def decide_identity(self, proposal: int, decision: str, *, decision_id: str, now: str,
                        target_key: str | None = None) -> dict:
        """Apply the user's decision on an identity proposal (§4.5). Returns
        {"decision", "item_key", "ids"} for the decision-log line. `same_item` needs `target_key`, one of
        the proposal's candidate entries; the entry keeps its IDs, is moved to the observed key if that
        differs (old key becomes an alias) and records the observation. `different_item` creates a new
        entry with new IDs; it is refused while the observed key is occupied by another entry (rev5.2 does
        not say what happens to that entry, report item R-6). `defer` changes nothing but the proposal."""
        try:
            p = self.data["proposals"][proposal]
        except (IndexError, TypeError):
            raise IdentityDecisionError(f"no proposal #{proposal}")
        if p["decision"] is not None and p["decision"]["decision"] != "defer":
            raise IdentityDecisionError(f"proposal #{proposal} is already decided")
        key = p["candidate"]
        obs = p["evidence"]["observed"]
        c = Candidate(item_key=key, kind=p["evidence"]["kind"], source_sha256=obs["source_sha256"],
                      page=obs["page"], region_bbox=tuple(obs["region_bbox"]),
                      content_fingerprint=obs["content_fingerprint"],
                      options=tuple(p["evidence"]["options"]))
        ids = None
        if decision == "same_item":
            allowed = {x["item_key"] for x in p["evidence"]["candidates"]}
            if target_key not in allowed:
                raise IdentityDecisionError(f"target {target_key!r} is not a candidate of proposal #{proposal}")
            e = self.entry(target_key)
            if e["status"] != "active":
                raise IdentityDecisionError(f"{target_key!r} is retired; retired IDs are never revived")
            if e["kind"] != c.kind or len(e.get("options", [])) != len(c.options):
                raise IdentityDecisionError("same item needs the same kind and slot count (option identity "
                                            "is a separate decision)")
            if self.canonical_key(target_key) != key:
                self.rekey(target_key, key)
            e["content_fingerprint"] = c.content_fingerprint
            for eo, co in zip(e.get("options", []), c.options):
                eo["rel_bbox"], eo["text_fp"] = list(co["rel_bbox"]), co["text_fp"]
            self._observe(e, c, obs["run"], obs["seen_at"])
            ids = self._ids(e)
        elif decision == "different_item":
            if self.canonical_key(key) in self.data["entries"]:
                raise IdentityDecisionError(f"key {key!r} is occupied by another entry; rev5.2 does not define "
                                            "how two items share one key (report item R-6)")
            ids = self._create(key, c, obs["run"], now)
        elif decision != "defer":
            raise IdentityDecisionError(f"unknown identity decision {decision!r}")
        p["decision"] = {"decision": decision, "target": target_key, "decided_at": now, "decision_id": decision_id}
        return {"decision": decision, "item_key": key, "ids": ids}

    def promote_draft(self, draft_key: str, new_key: str) -> dict:
        """User promotion of a draft: the draft entry moves to the record key, the draft key becomes an
        alias, all IDs are kept (§4.4)."""
        if parse_item_key(draft_key)[0] != "dr":
            raise IdentityDecisionError(f"{draft_key!r} is not a draft key")
        if parse_item_key(new_key)[0] in ("dr", "legacy"):
            raise IdentityDecisionError(f"{new_key!r} is not a record key")
        e = self.entry(draft_key)
        if e is None or e["status"] != "active":
            raise IdentityDecisionError(f"no active draft entry for {draft_key!r}")
        if KIND_CODE[e["kind"]] != parse_item_key(new_key)[0]:
            raise IdentityDecisionError(f"{new_key!r} does not fit the draft's kind {e['kind']!r}")
        self.rekey(draft_key, new_key)
        return self._ids(e)


# ------------------------------------------------------------------ document check

def check_registry(data: dict) -> list[str]:
    errs: list[str] = []
    if not isinstance(data, dict):
        return ["registry is not an object"]
    if data.get("schema") != REGISTRY_SCHEMA:
        errs.append(f"schema must be {REGISTRY_SCHEMA!r}")
    if not isinstance(data.get("source_id"), str) or not SOURCE_ID.match(data["source_id"]):
        errs.append("invalid source_id")
    entries, aliases, props = data.get("entries"), data.get("aliases"), data.get("proposals")
    if not isinstance(entries, dict) or not isinstance(aliases, dict) or not isinstance(props, list):
        return errs + ["entries, aliases and proposals must be object, object, list"]
    seen_ids: dict[str, str] = {}
    for key, e in entries.items():
        try:
            code, src, _ = parse_item_key(key)
        except RegistryError as x:
            errs.append(str(x))
            continue
        if src is not None and src != data.get("source_id"):
            errs.append(f"{key}: key of another source")
        kind = e.get("kind") if isinstance(e, dict) else None
        if kind not in ID_FIELD:
            errs.append(f"{key}: invalid kind {kind!r}")
            continue
        if code not in ("dr", "legacy") and KIND_CODE[kind] != code:
            errs.append(f"{key}: kind {kind} does not fit the key")
        iid = e.get(ID_FIELD[kind])
        if not isinstance(iid, str) or not iid.startswith(ID_PREFIX[kind] + "_") or not RANDOM_ID.match(iid):
            errs.append(f"{key}: invalid {ID_FIELD[kind]} {iid!r}")
        ids = [iid] + [o.get("option_id") for o in e.get("options", [])]
        for i in ids:
            if i in seen_ids:
                errs.append(f"{key}: id {i} already used by {seen_ids[i]}")
            seen_ids[i] = key
        opts = e.get("options", [])
        if kind == "reading_passage" and "options" in e:
            errs.append(f"{key}: a passage has no options")
        if [o.get("slot") for o in opts] != list(range(1, len(opts) + 1)):
            errs.append(f"{key}: option slots must be 1..n in order")
        for o in opts:
            if not isinstance(o.get("option_id"), str) or not o["option_id"].startswith("opt_") \
                    or not RANDOM_ID.match(o["option_id"]):
                errs.append(f"{key}: invalid option_id {o.get('option_id')!r}")
            if o.get("status") not in ("active", "retired"):
                errs.append(f"{key}: invalid option status")
            if e.get("status") == "retired" and o.get("status") != "retired":
                errs.append(f"{key}: retired entry with an active option")
        if e.get("status") not in ("active", "retired"):
            errs.append(f"{key}: invalid status")
        if (e.get("status") == "retired") != bool(e.get("retired_reason")):
            errs.append(f"{key}: retired_reason must be set exactly when retired")
        if not isinstance(e.get("observations"), list) or not e["observations"]:
            errs.append(f"{key}: at least one observation required")
        else:
            for o in e["observations"]:
                if not isinstance(o.get("source_sha256"), str) or not SHA256.match(o["source_sha256"]):
                    errs.append(f"{key}: observation without a valid source_sha256")
    for old, new in aliases.items():
        try:
            parse_item_key(old)
            parse_item_key(new)
        except RegistryError as x:
            errs.append(f"alias: {x}")
            continue
        if old in entries:
            errs.append(f"alias {old!r} is also an entry key")
        cur, seen = new, {old}
        while cur in aliases:
            if cur in seen:
                errs.append(f"alias cycle at {old!r}")
                break
            seen.add(cur)
            cur = aliases[cur]
        else:
            if cur not in entries:
                errs.append(f"alias {old!r} points to no entry")
    for i, p in enumerate(props):
        if not isinstance(p, dict) or not {"candidate", "unmet_conditions", "evidence", "decision"} <= set(p):
            errs.append(f"proposal #{i}: missing fields")
    return errs


def copy_registry(reg: Registry) -> Registry:
    return Registry(copy.deepcopy(reg.data))
