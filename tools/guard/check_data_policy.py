"""Data-policy guard: block source material and learner data from entering Git.

Usage:
    python tools/guard/check_data_policy.py --staged             # pre-commit: index blobs
    python tools/guard/check_data_policy.py --pre-push REMOTE    # pre-push: refs on stdin
    python tools/guard/check_data_policy.py --revs REV...        # CI: commits from `git rev-list REV...`
    python tools/guard/check_data_policy.py --all                # = --revs --all (every reachable commit)
    python tools/guard/check_data_policy.py --paths PATH...      # working-tree files (manual use)
    (no arguments behaves like --staged)

Everything committed or pushed is read from Git OBJECTS (index entries, commit
trees, blobs via `git cat-file`), never from the working tree, so what is checked
is exactly what Git stores and uploads. Entry modes are checked too: symlinks
(120000) and submodules (160000) are rejected.

Defense layers, all fail-closed (anything the guard cannot inspect is blocked):
  1. Path/mode rules — top-level directory allowlist, data-directory names,
                       extension allowlist, forbidden types, secrets, no symlinks
                       or submodules.
  2. Content rules   — size, encoding, JSON must parse, no ingest/source keys,
                       question items only as synthetic fixtures, LF-only hooks,
                       no filter drivers (e.g. Git LFS) in .gitattributes.
  3. Text heuristics on EVERY text file and on commit/tag messages —
                       question-option layouts, answer-key tables.
  4. Fingerprints    — word 8-gram hashes of source text from the data directory.
                       Required (missing file = failure) once the guard policy is
                       `operational` or ingestion has started (tools/guard/policy.json).
     4b. DOCX layer (G-1) — an independent second fingerprint set from the DOCX root
                       (TEPS_DOCX_DATA_DIR / teps.docxDataDir), required once that root
                       shows DOCX activity; text is checked against the union of both sets.

Pure functions are separated from Git I/O so they can be unit-tested.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import subprocess
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

# ---------------------------------------------------------------- path rules

ALLOWED_TOP_LEVEL_DIRS = {
    ".githooks", ".github", ".vscode",
    "backend", "contracts", "docs", "frontend", "pipeline",
    "schemas", "sql", "tests", "tools",
}
ALLOWED_TOP_LEVEL_FILES = {
    ".gitignore", ".gitattributes", ".editorconfig", ".env.example",
    "README.md", "LICENSE", "pyproject.toml", "uv.lock",
}
FORBIDDEN_DIR_NAMES = {
    "data", "source_data", "teps_data", "ingest", "ocr_output", "ocr_raw",
    "staging", "approved", "renders", "backups", "exports", "work",
    "scans", "pdfs", "sources", "uploads", "outputs", "learner_data", "private",
}
# G-1g (REGISTRY_V2_FINAL_SPEC.md §3.2.3): the DOCX root's own directory names. Additive only.
DOCX_FORBIDDEN_DIR_NAMES = {"originals", "dryrun", "archive"}
FORBIDDEN_DIR_NAMES |= DOCX_FORBIDDEN_DIR_NAMES
FORBIDDEN_EXTENSIONS = {
    ".pdf", ".tif", ".tiff", ".djvu", ".sqlite", ".sqlite3", ".db", ".dump",
    ".bak", ".hocr", ".docx", ".doc", ".xlsx", ".xls", ".hwp", ".zip", ".7z",
}
TEXT_EXTENSIONS = {
    ".py", ".pyi", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".json",
    ".md", ".toml", ".yaml", ".yml", ".sql", ".css", ".html", ".ini", ".cfg",
    ".lock", ".gitignore", ".gitattributes", ".editorconfig", ".example", ".sh",
}
# Shell scripts must stay LF-only (CRLF breaks /bin/sh under Git for Windows).
LF_ONLY_PREFIXES = (".githooks/",)
LF_ONLY_EXTENSIONS = {".sh"}
# Git index/tree modes that are allowed. 120000 = symlink, 160000 = gitlink (submodule).
ALLOWED_MODES = {"100644", "100755"}
EXECUTABLE_HOOKS = {".githooks/pre-commit", ".githooks/pre-push"}
MODE_REASONS = {"120000": "symbolic link (not allowed: content would not be inspected)",
                "160000": "submodule/gitlink (not allowed)"}
# Data-like text formats: only as synthetic fixtures whose first line says so.
DATA_TEXT_EXTENSIONS = {".txt", ".csv", ".tsv", ".jsonl", ".xml", ".log"}
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".svg"}
IMAGE_ALLOWED_PREFIXES = ("frontend/public/", "frontend/src/assets/", "docs/img/")
EXTENSIONLESS_ALLOWED = {"LICENSE", "Makefile"}
EXTENSIONLESS_ALLOWED_PREFIXES = (".githooks/",)

SYNTHETIC_FIXTURE_PREFIX = "tests/fixtures/synthetic/"
SYNTHETIC_TEXT_MARKER = "SYNTHETIC"
# Files that necessarily contain example patterns (kept tiny and explicit).
HEURISTIC_EXEMPT = {"tools/guard/check_data_policy.py", "tests/test_data_policy_guard.py"}

# ------------------------------------------------------------- content rules

PROVENANCE_KEYS = {"provenance", "ingest", "source_sha256", "source_number", "source_pages"}
ITEM_KINDS = {"reading_passage", "reading_question", "vocabulary_question", "glossary_entry"}
MAX_BYTES = 512 * 1024

OPTION_RUN_LIMIT = 2          # >= this many complete (a)…(d) runs → blocked
ANSWER_KEY_RUN_LIMIT = 10     # >= this many consecutive "n letter" pairs → blocked
SHINGLE_N = 8
FINGERPRINT_HIT_LIMIT = 3


@dataclass(frozen=True)
class Violation:
    path: str
    reason: str

    def __str__(self) -> str:
        return f"{self.path}: {self.reason}"


def _norm(path: str) -> PurePosixPath:
    p = path.replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return PurePosixPath(p)


def _contains_key(obj: object, keys: set[str]) -> bool:
    if isinstance(obj, dict):
        return any(k in keys or _contains_key(v, keys) for k, v in obj.items())
    if isinstance(obj, list):
        return any(_contains_key(v, keys) for v in obj)
    return False


def check_path(path: str) -> list[Violation]:
    """Rules that depend only on the file's path."""
    p = _norm(path)
    posix = str(p)
    name = p.name
    suffix = p.suffix.lower() if p.suffix else (name.lower() if name.startswith(".") else "")
    out: list[Violation] = []

    if len(p.parts) == 1:
        if name not in ALLOWED_TOP_LEVEL_FILES:
            out.append(Violation(posix, "unexpected top-level file (update guard allowlist if intended)"))
    elif p.parts[0] not in ALLOWED_TOP_LEVEL_DIRS:
        out.append(Violation(posix, f"unexpected top-level directory '{p.parts[0]}'"))

    if any(part.lower() in FORBIDDEN_DIR_NAMES for part in p.parts[:-1]):
        out.append(Violation(posix, "file inside a data directory"))

    if name == ".env" or (name.startswith(".env.") and name != ".env.example"):
        out.append(Violation(posix, "secrets file"))
    elif suffix in FORBIDDEN_EXTENSIONS:
        out.append(Violation(posix, f"forbidden file type '{suffix}'"))
    elif suffix in IMAGE_EXTENSIONS:
        if not posix.startswith(IMAGE_ALLOWED_PREFIXES):
            out.append(Violation(posix, "image outside UI asset folders (page renders are not allowed)"))
    elif suffix in DATA_TEXT_EXTENSIONS:
        if not posix.startswith(SYNTHETIC_FIXTURE_PREFIX):
            out.append(Violation(posix, f"'{suffix}' data file outside {SYNTHETIC_FIXTURE_PREFIX}"))
    elif suffix == "":
        if name not in EXTENSIONLESS_ALLOWED and not posix.startswith(EXTENSIONLESS_ALLOWED_PREFIXES):
            out.append(Violation(posix, "file without extension"))
    elif suffix not in TEXT_EXTENSIONS:
        out.append(Violation(posix, f"file type '{suffix}' not in allowlist"))
    return out


# ------------------------------------------------------------ text heuristics

_OPTION_RE = re.compile(r"\(([a-d])\)\s+[A-Za-z]")
_KEY_PAIR_RE = re.compile(r"(?<![\w.])(\d{1,2})\s*[.):\-]?\s*\(?([a-dA-D])\)?(?![\w])")


def count_option_runs(text: str) -> int:
    """Number of complete (a) (b) (c) (d) sequences, each followed by a word."""
    runs, expected = 0, "a"
    for m in _OPTION_RE.finditer(text):
        letter = m.group(1)
        if letter == expected:
            expected = chr(ord(expected) + 1)
            if expected == "e":
                runs, expected = runs + 1, "a"
        else:
            expected = "b" if letter == "a" else "a"
    return runs


def longest_answer_key_run(text: str) -> int:
    """Longest run of consecutively numbered 'n letter' pairs (e.g. '1 b 2 d 3 a')."""
    best = cur = 0
    prev = None
    for m in _KEY_PAIR_RE.finditer(text):
        n = int(m.group(1))
        cur = cur + 1 if prev is not None and n == prev + 1 else 1
        prev = n
        best = max(best, cur)
    return best


# ---------------------------------------------------------------- fingerprints

def _words(text: str) -> list[str]:
    text = unicodedata.normalize("NFKC", text).lower()
    return re.findall(r"[a-z0-9']+", text)


def shingle_hashes(text: str, n: int = SHINGLE_N) -> set[str]:
    """Hashes of word n-grams. The importer writes these for approved content
    to TEPS_DATA_DIR/guard/fingerprints.txt (hashes only, never text)."""
    w = _words(text)
    return {
        hashlib.sha256(" ".join(w[i:i + n]).encode()).hexdigest()[:16]
        for i in range(len(w) - n + 1)
    }


# --------------------------------------------------------------- content rules

def check_content(path: str, data: bytes, fingerprints: set[str] | None = None) -> list[Violation]:
    p = _norm(path)
    posix = str(p)
    suffix = p.suffix.lower()
    out: list[Violation] = []

    if len(data) > MAX_BYTES:
        out.append(Violation(posix, f"file larger than {MAX_BYTES // 1024} KiB"))

    if suffix in IMAGE_EXTENSIONS - {".svg"}:
        return out  # binary asset already restricted by path rules

    try:
        text = data.decode("utf-8-sig")       # tolerate a UTF-8 BOM (Windows editors)
    except UnicodeDecodeError:
        out.append(Violation(posix, "not valid UTF-8 text (binary content cannot be inspected)"))
        return out

    if (posix.startswith(LF_ONLY_PREFIXES) or suffix in LF_ONLY_EXTENSIONS) and "\r" in text:
        out.append(Violation(posix, "shell/hook script contains CR (CRLF) line endings; must be LF"))

    if p.name == ".gitattributes":
        for n, line in enumerate(text.splitlines(), 1):
            body = line.split("#", 1)[0]
            if re.search(r"(^|\s)(-|!)?filter(=|\s|$)", body) or "lfs" in body.lower():
                out.append(Violation(posix, f"line {n}: filter drivers / Git LFS are not allowed "
                                            "(content would bypass inspection)"))

    in_fixtures = posix.startswith(SYNTHETIC_FIXTURE_PREFIX)

    if suffix in DATA_TEXT_EXTENSIONS and in_fixtures:
        if not text.lstrip().startswith(SYNTHETIC_TEXT_MARKER):
            out.append(Violation(posix, f"fixture text file must start with '{SYNTHETIC_TEXT_MARKER}'"))

    if suffix == ".json":
        try:
            obj = json.loads(text)
        except json.JSONDecodeError as e:
            out.append(Violation(posix, f"malformed JSON cannot be inspected ({e.msg}, line {e.lineno})"))
            obj = None
        if obj is not None and not posix.startswith("schemas/"):
            is_synthetic = isinstance(obj, dict) and obj.get("synthetic") is True
            if _contains_key(obj, PROVENANCE_KEYS) and not (in_fixtures and is_synthetic):
                out.append(Violation(posix, "JSON carries ingest/source metadata"))
            is_item = isinstance(obj, dict) and (obj.get("kind") in ITEM_KINDS or "record_type" in obj)
            if is_item:
                if not in_fixtures:
                    out.append(Violation(posix, "content item outside tests/fixtures/synthetic/"))
                elif not is_synthetic:
                    out.append(Violation(posix, 'fixture item lacks "synthetic": true'))

    if posix not in HEURISTIC_EXEMPT:
        if count_option_runs(text) >= OPTION_RUN_LIMIT:
            out.append(Violation(posix, "text looks like extracted questions ((a)–(d) option blocks)"))
        if longest_answer_key_run(text) >= ANSWER_KEY_RUN_LIMIT:
            out.append(Violation(posix, "text looks like an answer-key table"))
        if fingerprints:
            hits = len(shingle_hashes(text) & fingerprints)
            if hits >= FINGERPRINT_HIT_LIMIT:
                out.append(Violation(posix, f"text matches source content ({hits} fingerprint hits)"))
    return out


def check_file(path: str, data: bytes | None, fingerprints: set[str] | None = None,
               mode: str | None = None) -> list[Violation]:
    """All rules for one file. `mode` is the Git entry mode when known."""
    out = check_path(path)
    if mode == "100644" and str(_norm(path)) in EXECUTABLE_HOOKS:
        out.append(Violation(str(_norm(path)), "hook must be stored executable (mode 100755); "
                                               "otherwise Git silently skips it on Linux/macOS"))
    if mode is not None and mode not in ALLOWED_MODES:
        out.append(Violation(str(_norm(path)), MODE_REASONS.get(mode, f"unsupported Git file mode {mode}")))
        return out                      # a symlink's blob is just a target path; nothing more to inspect
    if data is None:
        out.append(Violation(str(_norm(path)), "content unreadable — cannot be inspected"))
    else:
        out += check_content(path, data, fingerprints)
    return out


def check_message(label: str, text: str, fingerprints: set[str] | None = None) -> list[Violation]:
    """Commit/tag messages are uploaded too: apply the text heuristics and fingerprints."""
    out: list[Violation] = []
    if count_option_runs(text) >= OPTION_RUN_LIMIT:
        out.append(Violation(label, "message looks like extracted questions ((a)–(d) option blocks)"))
    if longest_answer_key_run(text) >= ANSWER_KEY_RUN_LIMIT:
        out.append(Violation(label, "message looks like an answer-key table"))
    if fingerprints:
        hits = len(shingle_hashes(text) & fingerprints)
        if hits >= FINGERPRINT_HIT_LIMIT:
            out.append(Violation(label, f"message matches source content ({hits} fingerprint hits)"))
    return out


# --------------------------------------------------------- fingerprint policy

POLICY_FILE = Path(__file__).with_name("policy.json")
_FP_LINE = re.compile(r"^[0-9a-f]{16}$")


@dataclass
class FingerprintState:
    fingerprints: set[str] | None
    violation: Violation | None = None
    notice: str | None = None


def parse_fingerprint_file(path: Path) -> set[str]:
    """Strict parser: non-empty, every non-blank line 16 lowercase hex chars."""
    lines = [ln.strip() for ln in path.read_text(encoding="ascii").splitlines() if ln.strip()]
    if not lines:
        raise ValueError("fingerprint file is empty")
    bad = [ln for ln in lines if not _FP_LINE.match(ln)]
    if bad:
        raise ValueError(f"{len(bad)} malformed line(s)")
    return set(lines)


# Fingerprint set integrity (m1/fingerprint-integrity).
# The writer (pipeline/fingerprints.py) records, next to fingerprints.txt, a manifest describing
# which registered PDFs (by SHA-256 of the file) and which pages were processed, with per-page and
# per-engine extraction status. The guard re-checks that record against the files it can see:
# the PDFs on disk, the ingest registry and fingerprints.txt itself.
# The manifest is a VERIFICATION RECORD, not a proof of pipeline completeness: it is written by
# local code and can be forged by anyone with write access to the data directory. The guard
# protects against accidents (partial, interrupted, stale or edited sets), not against deliberate
# forgery by the machine's owner.
FP_MANIFEST_NAME = "fingerprints.manifest.json"
FP_MANIFEST_SCHEMA = "teps-fingerprint-manifest/2"
FP_LOCK_NAME = "fingerprints.lock"            # finalization marker (guard blocks while present)
PIPELINE_LOCK_NAME = "pipeline.lock"          # single-writer lock for all pipeline writes
LOCK_DIR = "locks"
INGEST_MANIFEST_SCHEMA = "teps-ingest-manifest/2"
SOURCE_PDF_DIR = "source_pdfs"
BLANK_INK_MAX = 0.002          # a page is "blank" only if 0 <= ink_ratio <= 0.2 % of its pixels
ENGINE_STATUSES = {"ok", "empty", "failed"}
SOURCE_KINDS = {"reading", "vocabulary"}
_HEX64 = re.compile(r"[0-9a-f]{64}")


class DataPathError(ValueError):
    """A registry path is malformed or escapes data_dir/source_pdfs."""


def _is_int(x: object) -> bool:
    return isinstance(x, int) and not isinstance(x, bool)


def _is_num(x: object) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def valid_ink_ratio(x: object) -> bool:
    """Any page: ink ratio is absent (None) or a finite fraction in [0, 1]."""
    return x is None or (_is_num(x) and math.isfinite(x) and 0.0 <= x <= 1.0)


def is_blank_ink(x: object) -> bool:
    """Blank-page evidence. Shared by writer and guard: finite and 0 <= x <= BLANK_INK_MAX.
    NaN, +/-Infinity, negatives, booleans, strings and values above the limit are rejected."""
    return _is_num(x) and math.isfinite(x) and 0.0 <= x <= BLANK_INK_MAX


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def check_rel_path_syntax(rel: object) -> list[str]:
    """Registry paths are relative POSIX paths under source_pdfs/ with no '.', '..', empty,
    drive, backslash or colon components. Returns the components."""
    if not isinstance(rel, str) or not rel:
        raise DataPathError("path must be a non-empty string")
    if rel.startswith("/") or "\\" in rel or ":" in rel:
        raise DataPathError(f"{rel!r}: absolute paths, drive letters, backslashes and ':' are not allowed")
    parts = rel.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise DataPathError(f"{rel!r}: empty, '.' or '..' path components are not allowed")
    if len(parts) < 2 or parts[0].lower() != SOURCE_PDF_DIR:
        raise DataPathError(f"{rel!r}: must be under {SOURCE_PDF_DIR}/")
    return parts


def _is_link(p: Path) -> bool:
    is_junction = getattr(p, "is_junction", None)          # Python 3.12+: NTFS junctions
    return p.is_symlink() or bool(is_junction and is_junction())


def safe_source_path(data_dir: Path, rel: object) -> Path:
    """Validated real path of a registered PDF. Rejects bad syntax, any symlink/junction component
    (source_pdfs itself included) and any result outside data_dir/source_pdfs after resolution.
    Comparison follows the platform: case-insensitive on Windows, case-sensitive elsewhere."""
    parts = check_rel_path_syntax(rel)
    root = data_dir.resolve()
    cur = data_dir
    for part in parts:
        cur = cur / part
        if _is_link(cur):
            raise DataPathError(f"{rel!r}: passes through a symbolic link or junction ({part})")
    real = cur.resolve()
    allowed = (root / SOURCE_PDF_DIR).resolve()
    # PurePath comparison is case-insensitive on Windows and case-sensitive on POSIX.
    if real == allowed or not real.is_relative_to(allowed):
        raise DataPathError(f"{rel!r}: resolves outside {SOURCE_PDF_DIR}/")
    return real


def validate_registry_doc(reg: object) -> dict[str, dict]:
    """Shape/type/range check of ingest/manifest.json → {source_sha256: entry}. Raises ValueError."""
    if not isinstance(reg, dict):
        raise ValueError("registry is not a JSON object")
    if reg.get("schema") != INGEST_MANIFEST_SCHEMA:
        raise ValueError(f"unknown schema {reg.get('schema')!r}")
    sources = reg.get("sources")
    if not isinstance(sources, list):
        raise ValueError("'sources' must be a list")
    out: dict[str, dict] = {}
    paths: set[str] = set()
    for i, e in enumerate(sources):
        where = f"sources[{i}]"
        if not isinstance(e, dict):
            raise ValueError(f"{where} must be an object")
        sha = e.get("source_sha256")
        if not (isinstance(sha, str) and _HEX64.fullmatch(sha)):
            raise ValueError(f"{where}.source_sha256 must be 64 lowercase hex characters")
        if not (_is_int(e.get("page_count")) and e["page_count"] >= 1):
            raise ValueError(f"{where}.page_count must be an integer >= 1")
        if e.get("kind") not in SOURCE_KINDS:
            raise ValueError(f"{where}.kind must be one of {sorted(SOURCE_KINDS)}")
        if not (_is_int(e.get("size")) and e["size"] >= 0):
            raise ValueError(f"{where}.size must be an integer >= 0")
        if not _is_int(e.get("mtime_ns")):
            raise ValueError(f"{where}.mtime_ns must be an integer")
        try:
            check_rel_path_syntax(e.get("path"))
        except DataPathError as err:
            raise ValueError(f"{where}.path: {err}") from None
        key = e["path"].lower()
        if sha in out or key in paths:
            raise ValueError(f"{where}: duplicate registration of {sha[:12]} / {e['path']}")
        out[sha] = e
        paths.add(key)
    return out


def load_registry(data_dir: Path) -> dict[str, dict]:
    """ingest/manifest.json → {source_sha256: entry}. Raises on any inconsistency."""
    return validate_registry_doc(json.loads((data_dir / "ingest" / "manifest.json").read_text(encoding="utf-8")))


def validate_manifest_doc(man: object) -> str | None:
    """Shape/type/range check of fingerprints.manifest.json. Returns a reason or None."""
    if not isinstance(man, dict):
        return "manifest is not a JSON object"
    if man.get("schema") != FP_MANIFEST_SCHEMA:
        return "fingerprint manifest has an unknown schema"
    if man.get("status") != "complete":
        return f"fingerprint manifest status is {man.get('status')!r}, not 'complete'"
    if not _is_int(man.get("shingle_n")):
        return "manifest.shingle_n must be an integer"
    if not (_is_int(man.get("fingerprint_count")) and man["fingerprint_count"] >= 0):
        return "manifest.fingerprint_count must be an integer >= 0"
    if not (isinstance(man.get("fingerprints_sha256"), str) and _HEX64.fullmatch(man["fingerprints_sha256"])):
        return "manifest.fingerprints_sha256 must be 64 lowercase hex characters"
    sources = man.get("sources")
    if not isinstance(sources, list):
        return "manifest.sources must be a list"
    for i, src in enumerate(sources):
        w = f"manifest.sources[{i}]"
        if not isinstance(src, dict):
            return f"{w} must be an object"
        if not (isinstance(src.get("source_sha256"), str) and _HEX64.fullmatch(src["source_sha256"])):
            return f"{w}.source_sha256 must be 64 lowercase hex characters"
        if not (_is_int(src.get("page_count")) and src["page_count"] >= 1):
            return f"{w}.page_count must be an integer >= 1"
        pages = src.get("pages")
        if not isinstance(pages, list):
            return f"{w}.pages must be a list"
        for j, p in enumerate(pages):
            pw = f"{w}.pages[{j}]"
            if not isinstance(p, dict):
                return f"{pw} must be an object"
            if not (_is_int(p.get("page")) and p["page"] >= 1):
                return f"{pw}.page must be an integer >= 1"
            if not isinstance(p.get("status"), str):
                return f"{pw}.status must be a string"
            if not valid_ink_ratio(p.get("ink_ratio")):
                return f"{pw}.ink_ratio must be null or a finite number in [0, 1] (got {p.get('ink_ratio')!r})"
            engines = p.get("engines")
            if not isinstance(engines, dict) or not engines:
                return f"{pw}: no per-engine extraction record"
            for k, v in engines.items():
                if not isinstance(v, dict):
                    return f"{pw}.engines[{k!r}] must be an object"
                if not isinstance(v.get("status"), str):
                    return f"{pw}.engines[{k!r}].status must be a string"
                if not (_is_int(v.get("words")) and v["words"] >= 0):
                    return f"{pw}.engines[{k!r}].words must be an integer >= 0"
    return None


def read_lock_owner(path: Path) -> str:
    """Human-readable owner of a lock file for messages (best effort)."""
    try:
        info = json.loads(path.read_text(encoding="utf-8"))
        return (f"pid {info.get('pid')} on host {info.get('host')!r}, state {info.get('state')!r}, "
                f"since {info.get('created_at')}")
    except Exception:
        return "owner unreadable"


def check_page_record(sha: str, p: dict) -> str | None:
    """A finalized page must be either cleanly extracted ('ok') or evidently blank ('blank').
    Shape and types were validated by validate_manifest_doc beforehand."""
    tag = f"source {sha[:12]} p{p['page']}"
    st = {k: v["status"] for k, v in p["engines"].items()}
    words = {k: v["words"] for k, v in p["engines"].items()}
    if any(x not in ENGINE_STATUSES for x in st.values()):
        return f"{tag}: unknown engine status {st}"
    if p["status"] == "ok":
        if "failed" in st.values():
            return f"{tag}: marked ok although an engine failed {st}"
        if not any(st[k] == "ok" and words[k] > 0 for k in st):
            return f"{tag}: marked ok without extracted words"
        return None
    if p["status"] == "blank":
        if any(x != "empty" for x in st.values()) or any(w != 0 for w in words.values()):
            return f"{tag}: marked blank but an engine returned text or failed {st}"
        if not is_blank_ink(p.get("ink_ratio")):
            return (f"{tag}: marked blank without valid evidence (ink_ratio={p.get('ink_ratio')!r}; "
                    f"must be finite and 0 <= x <= {BLANK_INK_MAX})")
        return None
    return f"{tag}: status {p['status']!r} is not a finalized state"


def verify_source_files(data_dir: Path, registry: dict[str, dict]) -> str | None:
    """Registered PDFs must still be exactly the files that were registered, live inside
    data_dir/source_pdfs without symlinks, and no PDF may sit in source_pdfs/ unregistered.

    The SHA-256 of every registered PDF is recomputed on EVERY call. Size and mtime are never
    used to skip hashing: content can change while both are kept or restored (same-size edit,
    then mtime reset). They are only reported as diagnostics when the hash differs."""
    for sha, e in registry.items():
        try:
            f = safe_source_path(data_dir, e["path"])
        except DataPathError as err:
            return f"registered source {sha[:12]}: {err}"
        if not f.is_file():
            return f"registered source {sha[:12]} ({e['path']}) is missing"
        if file_sha256(f) != sha:
            st = f.stat()
            hints = []
            if st.st_size != e.get("size"):
                hints.append("size changed")
            if st.st_mtime_ns != e.get("mtime_ns"):
                hints.append("mtime changed")
            note = ", ".join(hints) or "size and mtime unchanged — content edited silently"
            return (f"source {e['path']} changed since registration ({note}); "
                    f"re-register it and rebuild fingerprints")
    registered_paths = {e["path"].lower() for e in registry.values()}
    root = data_dir / SOURCE_PDF_DIR
    if _is_link(root):
        return f"{SOURCE_PDF_DIR}/ is a symbolic link or junction"
    if root.exists():
        for f in root.rglob("*"):
            if _is_link(f):
                return f"symbolic link or junction inside {SOURCE_PDF_DIR}/: {f.relative_to(data_dir).as_posix()}"
            if f.is_file() and f.suffix.lower() == ".pdf":
                rel = f.relative_to(data_dir).as_posix()
                if rel.lower() not in registered_paths:
                    return f"unregistered source PDF {rel} (register it before committing)"
    return None


def verify_fingerprint_set(data_dir: Path) -> str | None:
    """Return a reason string if the fingerprint set is incomplete or untrustworthy, else None."""
    guard_dir = data_dir / "guard"
    fp_file = guard_dir / "fingerprints.txt"
    lock = guard_dir / FP_LOCK_NAME
    if lock.exists():
        return (f"fingerprint finalization in progress or interrupted (lock present: {read_lock_owner(lock)}); "
                f"rerun build_fingerprints(recover_stale_lock=True) once no pipeline is running")
    try:
        man = json.loads((guard_dir / FP_MANIFEST_NAME).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return f"{FP_MANIFEST_NAME} missing (fingerprints not finalized by the writer)"
    except Exception as e:
        return f"{FP_MANIFEST_NAME} unreadable ({e})"
    problem = validate_manifest_doc(man)
    if problem:
        return problem
    if man["shingle_n"] != SHINGLE_N:
        return f"fingerprints built with shingle_n={man['shingle_n']}, guard uses {SHINGLE_N}"
    raw = fp_file.read_bytes()
    if hashlib.sha256(raw).hexdigest() != man["fingerprints_sha256"]:
        return "fingerprints.txt does not match its manifest hash (partial write or edited)"
    lines = [ln for ln in raw.decode("ascii").splitlines() if ln.strip()]
    if len(set(lines)) != len(lines):
        return "fingerprints.txt contains duplicate hashes"
    if man["fingerprint_count"] != len(lines):
        return "fingerprint count does not match the manifest"

    done: dict[str, int] = {}
    for src in man["sources"]:
        sha = src["source_sha256"]
        if sha in done:
            return f"source {sha[:12]} listed twice in the manifest"
        n = src["page_count"]
        nums = sorted(p["page"] for p in src["pages"])
        if nums != list(range(1, n + 1)):
            return f"source {sha[:12]}: pages processed do not cover 1..{n} exactly once"
        for p in src["pages"]:
            problem = check_page_record(sha, p)
            if problem:
                return problem
        done[sha] = n
    if not done:
        return "fingerprint manifest lists no sources"

    if not (data_dir / "ingest").exists():
        return "fingerprints exist but ingest/ is missing; cannot verify which PDFs they cover"
    try:
        registry = load_registry(data_dir)
    except Exception as e:
        return f"ingest/manifest.json missing or invalid ({e}); cannot verify fingerprint coverage"
    problem = verify_source_files(data_dir, registry)
    if problem:
        return problem
    for sha, e in registry.items():
        if sha not in done:
            return (f"registered source {e['path']} ({sha[:12]}) has no fingerprints "
                    f"(registered or changed after the last fingerprint build)")
        if done[sha] != e["page_count"]:
            return f"source {sha[:12]}: fingerprinted {done[sha]} pages, PDF has {e['page_count']}"
    extra = sorted(set(done) - set(registry))
    if extra:
        return f"manifest covers unregistered source(s) {[x[:12] for x in extra]} (stale or edited manifest)"
    return None


def _resolve_data_dir(d: Path, label: str):
    """Fingerprint state for a configured data dir: a final FingerprintState, or (fp_file, started)."""
    fp_file = d / "guard" / "fingerprints.txt"
    pdf_root = d / SOURCE_PDF_DIR
    has_pdfs = pdf_root.exists() and any(f.suffix.lower() == ".pdf" for f in pdf_root.rglob("*"))
    started = ((d / "ingest").exists() or (d / "db").exists() or fp_file.exists()
               or (d / "guard" / FP_LOCK_NAME).exists() or has_pdfs)
    if (d / "guard" / FP_LOCK_NAME).exists() and not fp_file.exists():
        return FingerprintState(None, Violation(label, "fingerprint build interrupted (lock present: "
                                                       f"{read_lock_owner(d / 'guard' / FP_LOCK_NAME)}, "
                                                       "no fingerprint file); rerun the writer"))
    if fp_file.exists():
        try:
            fps = parse_fingerprint_file(fp_file)
        except Exception as e:
            return FingerprintState(None, Violation(label, f"fingerprint file {fp_file} unusable ({e})"))
        problem = verify_fingerprint_set(d)
        if problem:
            return FingerprintState(None, Violation(label, f"fingerprint set not trusted: {problem}"))
        return FingerprintState(fps)
    return fp_file, started


def resolve_fingerprints(policy_path: Path, data_dir: str | None, ci: bool) -> FingerprintState:
    """Decide whether fingerprints are required and load them. Fail-closed:

    required  = policy phase is 'operational'  OR  the data dir shows ingestion has
                started (a PDF under source_pdfs/, ingest/ or db/, a fingerprint file or lock)
    required and not loadable → violation (blocks), except in CI, which by design
                has no data directory (documented limitation)
    a fingerprint file that exists but is malformed → violation, always
    """
    label = "<guard policy>"
    try:
        policy = json.loads(policy_path.read_text(encoding="utf-8"))
        phase = policy["phase"]
        if phase not in ("bootstrap", "operational"):
            raise ValueError(phase)
    except Exception as e:  # missing, unreadable, malformed: never silently skip
        return FingerprintState(None, Violation(label, f"{policy_path.name} missing or invalid ({e})"))

    fp_file = started = None
    if data_dir:
        try:
            early = _resolve_data_dir(Path(data_dir), label)
        except Exception as e:                       # D7: report, never traceback
            return FingerprintState(None, Violation(label, f"fingerprint verification failed unexpectedly "
                                                           f"({type(e).__name__}: {e}); blocking to be safe"))
        if isinstance(early, FingerprintState):
            return early
        fp_file, started = early

    required = phase == "operational" or bool(started)
    if not required:
        return FingerprintState(None, notice="guard: policy phase 'bootstrap' and no ingestion detected; "
                                             "fingerprint check not yet active")
    if ci:
        return FingerprintState(None, notice="guard: CI has no data directory; fingerprint layer skipped "
                                             "(local pre-commit/pre-push hooks enforce it)")
    if not data_dir:
        why = "TEPS_DATA_DIR / git config teps.dataDir not set"
    elif not Path(data_dir).is_dir():
        why = f"data directory {data_dir} not found"
    else:
        why = f"{fp_file} missing"
    reason = ("ingestion has started" if started else f"policy phase is '{phase}'")
    return FingerprintState(None, Violation(label, f"fingerprints required ({reason}) but {why}"))


# ------------------------------------------------------ DOCX fingerprint layer (G-1)
# REGISTRY_V2_FINAL_SPEC.md rev. 3.3 §3.2.3, G-1a…G-1h. A second, independent layer next to the OCR layer above.
# `resolve_fingerprints` (OCR) is not changed: same code, same triggers, same messages. The scanner checks a text
# against the UNION of both sets; with no DOCX set the OCR set is used unchanged, so an OCR-only setup behaves
# exactly as before. Same trust model as the OCR manifest: the DOCX manifest is a verification record written by
# local code; the layer protects against missing, partial, interrupted, stale or edited sets, not against a
# deliberate consistent forgery by the machine's owner.

DOCX_GUARD_DIR = "guard"
DOCX_FP_NAME = "docx_fingerprints.txt"
DOCX_FP_MANIFEST_NAME = "docx_fingerprints.manifest.json"
DOCX_FP_MANIFEST_SCHEMA = "teps-docx-fingerprint-manifest/1"
DOCX_FP_LOCK_NAME = "docx_fingerprints.lock"            # finalisation marker (blocks while present)
DOCX_REGISTRY_SCHEMA = "teps-s4-id-registry-docx/2"
DOCX_REGISTRY_NAME = "id_registry.json"
DOCX_ORIGINALS_DIR = "originals"
# G-1e: DOCX activity = any file under these root directories (staging lives under ingest/; a top-level staging/
# is covered too). archive/ and backups/ hold copies of registries and staging records, so they count as well.
DOCX_ACTIVITY_DIRS = ("originals", "ingest", "dryrun", "staging", "archive", "backups")
_DOCX_MANIFEST_KEYS = {"schema", "shingle_n", "fingerprints_sha256", "fingerprint_count", "sources"}
_DOCX_SOURCE_KEYS = {"source_id", "source_sha256", "normalization", "document_fingerprint", "paragraph_count"}
_DOCX_SOURCE_ID = re.compile(r"src_[a-z0-9][a-z0-9_]*")
_DOCX_ORIGINAL_NAME = re.compile(r"([0-9a-f]{64})\.docx")


def docx_text_fingerprints(paragraphs: list[str], n: int = SHINGLE_N) -> set[str]:
    """G-1c: the DOCX fingerprint set of one document = the existing `shingle_hashes` over the raw text of every
    paragraph, in document order, joined by a newline. Shared definition for the DOCX writer and the tests."""
    return shingle_hashes("\n".join(paragraphs), n)


def validate_docx_manifest_doc(man: object) -> str | None:
    """Shape/type check of docx_fingerprints.manifest.json (G-1d). Exact key sets: unknown keys are refused."""
    if not isinstance(man, dict):
        return "DOCX manifest is not a JSON object"
    if man.get("schema") != DOCX_FP_MANIFEST_SCHEMA:
        return "DOCX fingerprint manifest has an unknown schema"
    if set(man) != _DOCX_MANIFEST_KEYS:
        return f"DOCX manifest keys must be exactly {sorted(_DOCX_MANIFEST_KEYS)}"
    if not _is_int(man["shingle_n"]):
        return "DOCX manifest.shingle_n must be an integer"
    if not (_is_int(man["fingerprint_count"]) and man["fingerprint_count"] >= 1):
        return "DOCX manifest.fingerprint_count must be an integer >= 1"
    if not (isinstance(man["fingerprints_sha256"], str) and _HEX64.fullmatch(man["fingerprints_sha256"])):
        return "DOCX manifest.fingerprints_sha256 must be 64 lowercase hex characters"
    sources = man["sources"]
    if not isinstance(sources, list) or not sources:
        return "DOCX manifest.sources must be a non-empty list"
    for i, src in enumerate(sources):
        w = f"DOCX manifest.sources[{i}]"
        if not isinstance(src, dict) or set(src) != _DOCX_SOURCE_KEYS:
            return f"{w} must be an object with exactly the keys {sorted(_DOCX_SOURCE_KEYS)}"
        if not (isinstance(src["source_id"], str) and _DOCX_SOURCE_ID.fullmatch(src["source_id"])):
            return f"{w}.source_id must match src_[a-z0-9_]+"
        for k in ("source_sha256", "document_fingerprint"):
            if not (isinstance(src[k], str) and _HEX64.fullmatch(src[k])):
                return f"{w}.{k} must be 64 lowercase hex characters"
        if not (isinstance(src["normalization"], str) and src["normalization"]):
            return f"{w}.normalization must be a non-empty string"
        if not (_is_int(src["paragraph_count"]) and src["paragraph_count"] >= 1):
            return f"{w}.paragraph_count must be an integer >= 1"
    return None


def _walk_entries(top: Path):
    """Every entry below `top` without following links: yields (path, is_link, is_dir)."""
    for dirpath, dirnames, filenames in os.walk(top, followlinks=False):
        for name in sorted(dirnames) + sorted(filenames):
            p = Path(dirpath) / name
            yield p, _is_link(p), (name in dirnames)


def docx_activity(root: Path) -> str | None:
    """G-1e: a short description of the first DOCX activity found under the root, or None."""
    gd = root / DOCX_GUARD_DIR
    for name in (DOCX_FP_NAME, DOCX_FP_MANIFEST_NAME, DOCX_FP_LOCK_NAME):
        if (gd / name).exists() or _is_link(gd / name):
            return f"{DOCX_GUARD_DIR}/{name} present"
    for d in DOCX_ACTIVITY_DIRS:
        p = root / d
        if _is_link(p) or (p.exists() and not p.is_dir()):
            return f"{d} present"
        if p.is_dir():
            for _q, link, is_dir in _walk_entries(p):
                if link or not is_dir:
                    return f"files under {d}/"
    return None


def _docx_registry_problems(root: Path, by_sha: dict[str, dict]) -> str | None:
    """G-1f: every document of every DOCX registry under the root must be in the manifest (same source_id,
    normalization, document_fingerprint and paragraph_count). Unreadable registries block."""
    for p, link, is_dir in _walk_entries(root):
        if is_dir or p.name != DOCX_REGISTRY_NAME:
            continue
        rel = p.relative_to(root).as_posix()
        if link:
            return f"DOCX registry {rel} is a symbolic link or junction"
        try:
            reg = json.loads(p.read_bytes().decode("utf-8"))
        except Exception as e:
            return f"DOCX registry {rel} unreadable ({type(e).__name__}); cannot verify fingerprint coverage"
        if not isinstance(reg, dict) or reg.get("schema") != DOCX_REGISTRY_SCHEMA:
            return f"DOCX registry {rel} has an unknown schema; cannot verify fingerprint coverage"
        docs = reg.get("documents")
        if not isinstance(docs, list):
            return f"DOCX registry {rel}: documents must be a list"
        sid = reg.get("source_id")
        for i, doc in enumerate(docs):
            w = f"DOCX registry {rel} documents[{i}]"
            sha = doc.get("source_sha256") if isinstance(doc, dict) else None
            if not (isinstance(sha, str) and _HEX64.fullmatch(sha)):
                return f"{w}: invalid source_sha256"
            src = by_sha.get(sha)
            if src is None:
                return (f"{w} (source {sha[:12]}) has no DOCX fingerprints (recorded after the last fingerprint "
                        f"build, or the set is stale or edited)")
            if src["source_id"] != sid:
                return f"{w}: manifest lists source {sha[:12]} under another source_id"
            for k in ("normalization", "document_fingerprint", "paragraph_count"):
                if doc.get(k) != src[k]:
                    return f"{w}: {k} does not match the DOCX fingerprint manifest (stale or edited set)"
    return None


def _docx_originals_problems(root: Path, by_sha: dict[str, dict]) -> str | None:
    """G-1f (NI-3 = keep): every file under originals/ must be originals/<source_id>/<sha256>.docx, unchanged
    (SHA-256 recomputed on every call) and listed in the manifest. Links and other files block."""
    top = root / DOCX_ORIGINALS_DIR
    if _is_link(top):
        return f"{DOCX_ORIGINALS_DIR}/ is a symbolic link or junction"
    if not top.exists():
        return None
    if not top.is_dir():
        return f"{DOCX_ORIGINALS_DIR} is not a directory"
    for p, link, is_dir in _walk_entries(top):
        rel = p.relative_to(root).as_posix()
        if link:
            return f"symbolic link or junction inside {DOCX_ORIGINALS_DIR}/: {rel}"
        if is_dir:
            continue
        parts = p.relative_to(top).parts
        m = _DOCX_ORIGINAL_NAME.fullmatch(parts[-1]) if len(parts) == 2 else None
        if not m or not _DOCX_SOURCE_ID.fullmatch(parts[0]):
            return f"unexpected file {rel} (expected {DOCX_ORIGINALS_DIR}/<source_id>/<sha256>.docx)"
        sha = m.group(1)
        if file_sha256(p) != sha:
            return f"{rel} changed after it was stored (content hash differs from its name)"
        src = by_sha.get(sha)
        if src is None or src["source_id"] != parts[0]:
            return f"stored original {rel} has no DOCX fingerprints"
    return None


def verify_docx_fingerprint_set(root: Path) -> str | None:
    """G-1e/G-1f: a reason string if the DOCX fingerprint set is missing, incomplete or untrustworthy, else None."""
    gd = root / DOCX_GUARD_DIR
    lock = gd / DOCX_FP_LOCK_NAME
    if lock.exists() or _is_link(lock):
        return f"DOCX fingerprint finalisation in progress or interrupted (lock present: {read_lock_owner(lock)})"
    fp_file = gd / DOCX_FP_NAME
    for p in (fp_file, gd / DOCX_FP_MANIFEST_NAME):
        if _is_link(p):
            return f"{DOCX_GUARD_DIR}/{p.name} is a symbolic link or junction"
    if not fp_file.is_file():
        return f"{DOCX_FP_NAME} missing"
    try:
        man = json.loads((gd / DOCX_FP_MANIFEST_NAME).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return f"{DOCX_FP_MANIFEST_NAME} missing (DOCX fingerprints not finalised by the writer)"
    except Exception as e:
        return f"{DOCX_FP_MANIFEST_NAME} unreadable ({type(e).__name__})"
    problem = validate_docx_manifest_doc(man)
    if problem:
        return problem
    if man["shingle_n"] != SHINGLE_N:
        return f"DOCX fingerprints built with shingle_n={man['shingle_n']}, guard uses {SHINGLE_N}"
    raw = fp_file.read_bytes()
    if hashlib.sha256(raw).hexdigest() != man["fingerprints_sha256"]:
        return f"{DOCX_FP_NAME} does not match its manifest hash (partial write or edited)"
    try:
        lines = [ln.strip() for ln in raw.decode("ascii").splitlines() if ln.strip()]
    except UnicodeDecodeError:
        return f"{DOCX_FP_NAME} is not ASCII"
    if not lines or any(not _FP_LINE.match(ln) for ln in lines):
        return f"{DOCX_FP_NAME} is empty or has malformed lines"
    if len(set(lines)) != len(lines):
        return f"{DOCX_FP_NAME} contains duplicate hashes"
    if man["fingerprint_count"] != len(lines):
        return "DOCX fingerprint count does not match the manifest"
    by_sha: dict[str, dict] = {}
    for src in man["sources"]:
        if src["source_sha256"] in by_sha:
            return f"source {src['source_sha256'][:12]} listed twice in the DOCX manifest"
        by_sha[src["source_sha256"]] = src
    return _docx_registry_problems(root, by_sha) or _docx_originals_problems(root, by_sha)


def resolve_docx_fingerprints(docx_root: str | None, ci: bool) -> FingerprintState:
    """G-1a/b/e/f/h. Fail-closed:

    not configured            → notice "DOCX layer inactive" (WS-2a refuses real DOCX work in that case)
    configured, no directory  → violation (CI: notice, CI has no data root by design)
    configured, no activity   → notice, nothing loaded
    activity                  → the set is required: missing, locked, unverifiable, stale or edited → violation
                                (CI: only a missing set is skipped with a notice; a present but bad set blocks)
    any unexpected error      → violation
    """
    label = "<guard DOCX layer>"
    if not docx_root:
        return FingerprintState(None, notice="guard: DOCX layer inactive (TEPS_DOCX_DATA_DIR / git config "
                                             "teps.docxDataDir not set)")
    root = Path(docx_root)
    try:
        if not root.is_dir():
            if ci:
                return FingerprintState(None, notice="guard: CI has no DOCX root; DOCX layer skipped "
                                                     "(local pre-commit/pre-push hooks enforce it)")
            return FingerprintState(None, Violation(label, f"configured DOCX root {docx_root} is not an "
                                                           f"existing directory"))
        activity = docx_activity(root)
        if activity is None:
            return FingerprintState(None, notice="guard: DOCX root configured, no DOCX activity detected; "
                                                 "DOCX fingerprint check not yet active")
        gd = root / DOCX_GUARD_DIR
        if ci and not any((gd / n).exists() for n in (DOCX_FP_NAME, DOCX_FP_MANIFEST_NAME, DOCX_FP_LOCK_NAME)):
            return FingerprintState(None, notice="guard: CI has no DOCX fingerprints; DOCX layer skipped "
                                                 "(local pre-commit/pre-push hooks enforce it)")
        problem = verify_docx_fingerprint_set(root)
        if problem:
            return FingerprintState(None, Violation(label, f"DOCX fingerprints required ({activity}) but the set "
                                                           f"is not trusted: {problem}"))
        return FingerprintState(parse_fingerprint_file(gd / DOCX_FP_NAME))
    except Exception as e:                           # never a traceback, never a silent skip
        return FingerprintState(None, Violation(label, f"DOCX fingerprint verification failed unexpectedly "
                                                       f"({type(e).__name__}: {e}); blocking to be safe"))


def combined_fingerprints(ocr: FingerprintState, docx: FingerprintState) -> set[str] | None:
    """G-1a: the union of both layers. Without a DOCX set the OCR set is returned unchanged (OCR-only parity)."""
    if docx.fingerprints is None:
        return ocr.fingerprints
    if ocr.fingerprints is None:
        return set(docx.fingerprints)
    return ocr.fingerprints | docx.fingerprints


# ------------------------------------------------------------------- git I/O

class GuardError(RuntimeError):
    pass


def _git(*args: str, stdin: bytes | None = None) -> bytes:
    res = subprocess.run(["git", *args], input=stdin, capture_output=True)
    if res.returncode != 0:
        raise GuardError(f"git {' '.join(args)} failed: {res.stderr.decode(errors='replace').strip()}")
    return res.stdout


def _is_zero(sha: str) -> bool:
    return bool(sha) and set(sha) == {"0"}


def _decode_path(b: bytes) -> str:
    return b.decode("utf-8", errors="surrogateescape")


def parse_raw_z(out: bytes) -> list[tuple[str, str, str, str]]:
    """Parse `git diff --raw -z --no-renames` output → [(path, new_mode, new_sha, status)]."""
    toks = out.split(b"\0")
    entries, i = [], 0
    while i < len(toks) - 1:
        meta = toks[i].decode("ascii", errors="replace")
        if not meta.startswith(":"):
            i += 1
            continue
        parts = meta[1:].split()
        if len(parts) < 5:
            raise GuardError(f"unexpected raw diff line: {meta!r}")
        entries.append((_decode_path(toks[i + 1]), parts[1], parts[3], parts[4][0]))
        i += 2
    return entries


def parse_ls_tree_z(out: bytes) -> list[tuple[str, str, str, str]]:
    """Parse `git ls-tree -r -z` output → [(path, mode, sha, 'A')]."""
    entries = []
    for rec in out.split(b"\0"):
        if not rec:
            continue
        meta, _, path = rec.partition(b"\t")
        mode, _type, sha = meta.decode("ascii").split()
        entries.append((_decode_path(path), mode, sha, "A"))
    return entries


def _read_blob(sha: str) -> bytes | None:
    if _is_zero(sha):
        return None
    try:
        return _git("cat-file", "blob", sha)
    except GuardError:
        return None


def staged_entries() -> list[tuple[str, str, str, str]]:
    """Index entries that differ from HEAD (or from the empty tree on the first commit),
    including type changes (T) and unmerged entries; deletions excluded."""
    return [e for e in parse_raw_z(_git("diff", "--cached", "--raw", "-z", "--no-renames", "--no-abbrev"))
            if e[3] != "D"]


def commit_entries(commit: str) -> list[tuple[str, str, str, str]]:
    """Entries introduced by one commit vs. each parent (root commit: all files)."""
    out = _git("diff-tree", "-r", "-z", "-m", "--root", "--no-renames", "--no-abbrev", "--no-commit-id", commit)
    return [e for e in parse_raw_z(out) if e[3] != "D"]


def _message_of(obj: str, kind: str) -> str:
    raw = _git("cat-file", kind, obj).decode("utf-8", errors="replace")
    return raw.split("\n\n", 1)[1] if "\n\n" in raw else ""


class Scanner:
    def __init__(self, fingerprints: set[str] | None):
        self.fp = fingerprints
        self.violations: list[Violation] = []
        self._seen: set[tuple[str, str, str]] = set()
        self._seen_commits: set[str] = set()
        self.seen_tags: set[str] = set()
        self.excluded: list[str] = []
        self.files_checked = 0
        self.commits_checked = 0
        self.tags_checked = 0

    def entry(self, path: str, mode: str, sha: str, where: str = "") -> None:
        key = (path, mode, sha)
        if key in self._seen:
            return
        self._seen.add(key)
        self.files_checked += 1
        data = None if mode not in ALLOWED_MODES else _read_blob(sha)
        for v in check_file(path, data, self.fp, mode=mode):
            self.violations.append(Violation(v.path + (f" [{where}]" if where else ""), v.reason))

    def commit(self, sha: str) -> None:
        if sha in self._seen_commits:
            return
        self._seen_commits.add(sha)
        self.commits_checked += 1
        short = sha[:10]
        self.violations += check_message(f"<commit message {short}>", _message_of(sha, "commit"), self.fp)
        for path, mode, blob, _ in commit_entries(sha):
            self.entry(path, mode, blob, where=f"commit {short}")

    def commits(self, rev_args: list[str]) -> None:
        for sha in _git("rev-list", *rev_args).decode().split():
            self.commit(sha)


def _verified_commit(sha: str) -> str | None:
    """The commit `sha` peels to, if it exists locally; None for zero or unknown SHAs."""
    if _is_zero(sha):
        return None
    try:
        out = _git("rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}").decode().strip()
    except GuardError:
        return None
    return out or None


def peel(scanner: "Scanner", label: str, obj: str) -> tuple[str, str]:
    """Follow annotated tags (including tag → tag → …) to the final object, checking every
    tag message on the way exactly once. Returns (object sha, object type)."""
    otype = _git("cat-file", "-t", obj).decode().strip()
    hops = 0
    while otype == "tag":
        if obj not in scanner.seen_tags:
            scanner.seen_tags.add(obj)
            scanner.tags_checked += 1
            scanner.violations += check_message(f"<tag message {label} {obj[:10]}>",
                                                _message_of(obj, "tag"), scanner.fp)
        header = _git("cat-file", "tag", obj).decode(errors="replace").splitlines()
        obj = next(h.split()[1] for h in header if h.startswith("object "))
        otype = _git("cat-file", "-t", obj).decode().strip()
        hops += 1
        if hops > 64:
            raise GuardError(f"tag chain too deep at {label}")
    return obj, otype


def scan_target(scanner: "Scanner", label: str, obj: str, otype: str, exclude: list[str]) -> None:
    """Check a peeled object: commits (minus `exclude`), trees, or bare blobs."""
    if otype == "commit":
        scanner.commits([obj] + (["--not", *exclude] if exclude else []))
    elif otype == "tree":
        for path, mode, sha, _ in parse_ls_tree_z(_git("ls-tree", "-r", "-z", obj)):
            scanner.entry(path, mode, sha, where=f"tree {label}")
    else:                                               # a ref pointing straight at a blob
        scanner.entry(f"<{otype} referenced by {label}>", "100644", obj)


def parse_pre_push(stdin_text: str) -> list[tuple[str, str, str, str]]:
    updates = []
    for line in stdin_text.splitlines():
        if not line.strip():
            continue
        parts = line.split()
        if len(parts) != 4:
            raise GuardError(f"unexpected pre-push input: {line!r}")
        updates.append((parts[0], parts[1], parts[2], parts[3]))
    return updates


def scan_pre_push(scanner: "Scanner", remote: str, stdin_text: str) -> None:
    """Git pre-push protocol: one '<local ref> <local sha> <remote ref> <remote sha>' line per
    ref being pushed.

    Exclusion set = the REMOTE SHAs from stdin only. Git takes these from the remote's own ref
    advertisement during this push, so they prove the remote already has those commits and
    their ancestors. Local remote-tracking refs (refs/remotes/*) are never used: they can be
    stale or edited locally. Remote SHAs that are zero (new ref) or not present locally are
    simply not used, which can only enlarge the checked range. With several refs in one push,
    the union of all verified remote SHAs is excluded — each is a genuine remote commit.
    """
    updates = parse_pre_push(stdin_text)
    exclude = sorted({c for (_lr, _ls, _rr, rsha) in updates if (c := _verified_commit(rsha))})
    scanner.excluded = exclude
    for local_ref, local_sha, _remote_ref, _remote_sha in updates:
        if _is_zero(local_sha):
            continue                                    # ref deletion uploads nothing
        obj, otype = peel(scanner, local_ref, local_sha)
        scan_target(scanner, local_ref, obj, otype, exclude)


def scan_all(scanner: "Scanner") -> None:
    """CI / full audit: every commit reachable from any ref (blobs + messages), plus every
    annotated tag object reachable from any ref (messages, tag → tag chains), plus refs or
    tags pointing directly at trees or blobs."""
    scanner.commits(["--all"])
    refs = _git("for-each-ref", "--format=%(objectname) %(objecttype) %(refname)").decode()
    for line in refs.splitlines():
        sha, otype, ref = line.split(" ", 2)
        if otype == "commit":
            continue                                    # already covered by rev-list --all
        obj, target_type = peel(scanner, ref, sha)
        scan_target(scanner, ref, obj, target_type, exclude=[])


def scan_paths(scanner: Scanner, paths: list[str]) -> None:
    """Manual mode on working-tree files. Symlinks (the file or any parent) are rejected
    instead of followed."""
    cwd = Path.cwd()
    for a in paths:
        p = Path(a)
        try:
            rel_path = Path(os.path.relpath(os.path.abspath(p), cwd))
        except ValueError:                               # e.g. another drive on Windows
            rel_path = Path("..")
        if rel_path.parts[:1] == ("..",):
            scanner.violations.append(Violation(str(_norm(a)), "path outside the repository"))
            continue
        # Check every component inside the repo: the file itself and each parent directory.
        cur, linked = cwd, False
        for part in rel_path.parts:
            cur = cur / part
            if cur.is_symlink():
                linked = True
                break
        if linked:
            scanner.violations.append(Violation(str(_norm(a)), "path is or passes through a symbolic link"))
            continue
        rel = rel_path.as_posix()
        data = p.read_bytes() if p.is_file() else None
        scanner.files_checked += 1
        scanner.violations += check_file(rel, data, scanner.fp)


def _data_dir() -> str | None:
    env = os.environ.get("TEPS_DATA_DIR")
    if env:
        return env
    try:
        return _git("config", "--get", "teps.dataDir").decode().strip() or None
    except GuardError:
        return None


def _docx_data_dir() -> str | None:
    """G-1b: the DOCX root, from TEPS_DOCX_DATA_DIR or git config teps.docxDataDir (no default)."""
    env = os.environ.get("TEPS_DOCX_DATA_DIR")
    if env:
        return env
    try:
        return _git("config", "--get", "teps.docxDataDir").decode().strip() or None
    except GuardError:
        return None


def main(argv: list[str]) -> int:
    mode = argv[0] if argv else "--staged"
    rest = argv[1:]
    if mode not in ("--staged", "--pre-push", "--revs", "--all", "--paths"):
        mode, rest = "--paths", argv                     # bare paths, kept for convenience

    ci = os.environ.get("GITHUB_ACTIONS") == "true"
    try:
        state = resolve_fingerprints(POLICY_FILE, _data_dir(), ci)
        if state.notice:
            print(state.notice, file=sys.stderr)
        docx_state = resolve_docx_fingerprints(_docx_data_dir(), ci)          # G-1a: independent second layer
        if docx_state.notice:
            print(docx_state.notice, file=sys.stderr)
        scanner = Scanner(combined_fingerprints(state, docx_state))
        if state.violation:
            scanner.violations.append(state.violation)
        if docx_state.violation:
            scanner.violations.append(docx_state.violation)

        if mode == "--staged":
            for path, emode, sha, _ in staged_entries():
                scanner.entry(path, emode, sha, where="index")
        elif mode == "--pre-push":
            scan_pre_push(scanner, rest[0] if rest else "", sys.stdin.read())
        elif mode == "--revs":
            if not rest:
                raise GuardError("--revs needs rev-list arguments, e.g. --revs --all")
            scanner.commits(rest)
        elif mode == "--all":
            scan_all(scanner)
        else:
            scan_paths(scanner, rest)
    except GuardError as e:
        print(f"guard: internal error — blocking to be safe: {e}", file=sys.stderr)
        return 2
    except Exception as e:                           # D7: never only a traceback
        print(f"guard: unexpected internal error ({type(e).__name__}: {e}) — blocking to be safe",
              file=sys.stderr)
        return 2

    if scanner.violations:
        print("Data policy violation — blocked:", file=sys.stderr)
        for v in scanner.violations:
            print(f"  ✗ {v}", file=sys.stderr)
        print("Source material and learner data belong in TEPS_DATA_DIR, not Git.", file=sys.stderr)
        return 1
    print(f"guard: ok ({scanner.files_checked} file entries, {scanner.commits_checked} commits, "
          f"{scanner.tags_checked} annotated tags checked; {len(scanner.excluded)} remote SHAs excluded)",
          file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
