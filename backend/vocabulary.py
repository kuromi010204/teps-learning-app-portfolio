"""Learner vocabulary list v1 (B21): words the learner saves while practising, to review later.

Nothing is generated: no dictionary API, no AI call, no automatic meaning, part of speech or example. An entry holds
only what the learner typed or selected, plus a minimal reference to the question it came from:
    entry = {"entry_id", "word", "key", "note", "status": "new"|"learning"|"known",
             "refs": [{"source_id", "question_id"}], "created_at", "updated_at"}
Never stored: passage, stem or option sentences, excerpts, answers, AI analysis text. A word is at most
`MAX_WORDS` words / `MAX_WORD_CHARS` characters of Latin letters (with ' - . and spaces inside), so a sentence cannot be
saved as a "word"; the note is the learner's own text, limited to `MAX_NOTE` characters and never pre-filled.

Where: `<TEPS_PRACTICE_RECORDS>/vocabulary.json` (schema `teps-vocabulary/1`), the same directory and the same location
checks as the practice records (`backend.practice_records.records_dir`: not configured -> refused, inside the
repository or the DOCX data root -> refused; nothing is written elsewhere instead). It is separate from the DOCX data
root, registry, staging and the decision log. Writes are atomic (temporary file + replace).

Duplicates: one entry per normalised word (`key`: NFKC, lower case, single spaces, typographic apostrophe -> ').
Adding an existing word adds the question reference only if it is new and keeps the stored word, note and status;
the response says so, and the note is changed only on the vocabulary page.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import unicodedata
from pathlib import Path

from backend.practice import PracticeError, PracticeSet
from backend.practice_records import RecordsError, _now, records_dir

SCHEMA = "teps-vocabulary/1"
API = "teps-backend-vocabulary/1"
FILE = "vocabulary.json"
STATUSES = ("new", "learning", "known")
MAX_WORDS = 4
MAX_WORD_CHARS = 40
MAX_NOTE = 300
MAX_REFS = 20
MAX_ENTRIES = 5000
_WORD = re.compile(r"^[A-Za-z](?:[A-Za-z'.\-]|(?<! ) (?! ))*$")
_ENTRY = re.compile(r"^voc_[0-9a-f]{16}$")
_KEYS = {"entry_id", "word", "key", "note", "status", "refs", "created_at", "updated_at"}


def normalise(word) -> str:
    if not isinstance(word, str):
        raise RecordsError("word_invalid")
    w = unicodedata.normalize("NFKC", word).replace("’", "'").replace("‘", "'")
    w = " ".join(w.split())
    if not w or len(w) > MAX_WORD_CHARS or len(w.split(" ")) > MAX_WORDS or not _WORD.match(w) \
            or w.endswith((" ", "-", "'")):
        raise RecordsError("word_invalid")
    return w


def _note(note) -> str:
    if note is None:
        return ""
    if not isinstance(note, str) or len(note) > MAX_NOTE or any(ord(c) < 32 and c not in "\n\t" for c in note):
        raise RecordsError("note_invalid")
    return note.strip()


def _path(path, ps: PracticeSet, practice_root) -> Path:
    return records_dir(path, ps, practice_root).parent / FILE        # the records directory itself


def _valid_entry(e) -> bool:
    if not isinstance(e, dict) or set(e) != _KEYS or not _ENTRY.match(str(e["entry_id"])):
        return False
    try:
        w = normalise(e["word"])
        _note(e["note"])
    except RecordsError:
        return False
    refs = e["refs"]
    return (e["key"] == w.lower() and e["status"] in STATUSES and isinstance(refs, list) and len(refs) <= MAX_REFS
            and all(isinstance(r, dict) and set(r) == {"source_id", "question_id"}
                    and all(isinstance(v, str) for v in r.values()) for r in refs)
            and len({(r["source_id"], r["question_id"]) for r in refs}) == len(refs)
            and all(isinstance(e[k], str) for k in ("created_at", "updated_at")))


def _read(p: Path) -> list[dict]:
    if not p.exists():
        return []
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        raise RecordsError("vocabulary_unreadable") from None
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA or not isinstance(doc.get("entries"), list) \
            or not all(_valid_entry(e) for e in doc["entries"]) \
            or len({e["key"] for e in doc["entries"]}) != len(doc["entries"]):
        raise RecordsError("vocabulary_unreadable")
    return doc["entries"]


def _write(p: Path, entries: list[dict]) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    tmp.write_text(json.dumps({"schema": SCHEMA, "entries": entries}, ensure_ascii=False, indent=1, sort_keys=True),
                   encoding="utf-8")
    os.replace(tmp, p)


def _view(e: dict, ps: PracticeSet) -> dict:
    numbers = {q["question_id"]: q["number"] for q in ps.questions}
    return {"entry_id": e["entry_id"], "word": e["word"], "note": e["note"], "status": e["status"],
            "created_at": e["created_at"], "updated_at": e["updated_at"],
            "refs": [{"source_id": r["source_id"], "question_id": r["question_id"],
                      "number": numbers.get(r["question_id"]) if r["source_id"] == ps.source_id else None}
                     for r in e["refs"]]}


def add_word(path, ps: PracticeSet, word, *, note=None, question_id=None, practice_root=None) -> dict:
    p = _path(path, ps, practice_root)
    w = normalise(word)
    n = _note(note)
    if question_id is not None and question_id not in {q["question_id"] for q in ps.questions}:
        raise PracticeError("question_unknown")
    entries = _read(p)
    now = _now()
    ref = None if question_id is None else {"source_id": ps.source_id, "question_id": question_id}
    e = next((x for x in entries if x["key"] == w.lower()), None)
    if e is None:
        if len(entries) >= MAX_ENTRIES:
            raise RecordsError("vocabulary_full")
        e = {"entry_id": f"voc_{secrets.token_hex(8)}", "word": w, "key": w.lower(), "note": n, "status": "new",
             "refs": [ref] if ref else [], "created_at": now, "updated_at": now}
        entries.append(e)
        result = "added"
    else:
        result = "exists"
        if ref and ref not in e["refs"] and len(e["refs"]) < MAX_REFS:
            e["refs"].append(ref)
            e["updated_at"] = now
            result = "exists_ref_added"
    if result != "exists":
        _write(p, entries)
    return {"api": API, "status": "ok", "result": result, "note_ignored": result != "added" and bool(n),
            "entry": _view(e, ps)}


def list_words(path, ps: PracticeSet, *, q: str = "", status: str = "", practice_root=None) -> dict:
    p = _path(path, ps, practice_root)
    if status and status not in STATUSES:
        raise RecordsError("status_invalid")
    if not isinstance(q, str) or len(q) > 100:
        raise RecordsError("query_invalid")
    needle = " ".join(unicodedata.normalize("NFKC", q).replace("’", "'").split()).lower()
    entries = _read(p)
    counts = {s: sum(1 for e in entries if e["status"] == s) for s in STATUSES}
    hits = [e for e in entries if (not status or e["status"] == status)
            and (not needle or needle in e["key"] or needle in e["note"].lower())]
    hits.sort(key=lambda e: e["updated_at"], reverse=True)
    return {"api": API, "status": "ok", "total": len(entries), "counts": counts, "query": q, "filter": status,
            "entries": [_view(e, ps) for e in hits]}


def _find(entries: list[dict], entry_id) -> dict:
    e = next((x for x in entries if x["entry_id"] == entry_id), None) if isinstance(entry_id, str) else None
    if e is None:
        raise RecordsError("entry_unknown")
    return e


def update_word(path, ps: PracticeSet, entry_id, *, note=None, status=None, practice_root=None) -> dict:
    p = _path(path, ps, practice_root)
    if note is None and status is None:
        raise RecordsError("nothing_to_update")
    if status is not None and status not in STATUSES:
        raise RecordsError("status_invalid")
    n = None if note is None else _note(note)
    entries = _read(p)
    e = _find(entries, entry_id)
    if n is not None:
        e["note"] = n
    if status is not None:
        e["status"] = status
    e["updated_at"] = _now()
    _write(p, entries)
    return {"api": API, "status": "ok", "entry": _view(e, ps)}


def delete_word(path, ps: PracticeSet, entry_id, *, practice_root=None) -> dict:
    p = _path(path, ps, practice_root)
    entries = _read(p)
    e = _find(entries, entry_id)
    entries.remove(e)
    _write(p, entries)
    return {"api": API, "status": "ok", "deleted": e["entry_id"], "total": len(entries)}
