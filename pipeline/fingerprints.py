"""S0 registration + S5a checkpoints + S5b fingerprint writer (branch m1/fingerprint-integrity).

Flow:
  register_pdf()        S0. Binds a PDF FILE (inside data_dir/source_pdfs, no symlinks) to its
                        SHA-256, page count (read from the PDF), size and mtime in ingest/manifest.json.
  process_source()      S5a. Extracts pages through a caller-supplied function and saves one atomic,
                        checksummed checkpoint per page, bound to an ExtractionConfig. Interrupted runs
                        resume: a checkpoint is reused only if valid, final (ok/blank) AND produced with
                        the same config hash; otherwise the page is extracted again.
  build_fingerprints()  S5b. Finalizes fingerprints.txt + fingerprints.manifest.json from checkpoints of
                        EVERY registered source, only if every page is final under the current config.

Concurrency model (D1): one writer at a time per data directory. register_pdf, process_source,
build_fingerprints and write_fingerprints all take data_dir/locks/pipeline.lock. A second process
fails fast with LockedError (message names the owner and the next step) or waits up to
lock_wait_s seconds. Locks record pid/host/process start time; stale-lock recovery only happens when
explicitly requested and the owner is verifiably gone (see pipeline/locks.py).

Page status is derived (D2): failed = any engine failed, an invalid ink measurement, or no words while
the page is not provably blank; blank = every engine 'empty' AND ink_ratio finite with
0 <= ink_ratio <= BLANK_INK_MAX (same predicate as the guard); ok = no failure and some engine has words.

Writes are atomic: unique temp file (pid + random) -> fsync -> os.replace with bounded retry on
PermissionError (Windows sharing violations, D4) -> directory fsync on POSIX (not available on Windows, D9).

The manifest is a verification record, not a proof; deliberate consistent forgery is not detected.
Only hashes (16 hex chars each) are written to the guard directory, never text.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from pipeline.locks import LockedError, ProcessLock
from tools.guard.check_data_policy import (
    BLANK_INK_MAX, FP_LOCK_NAME, FP_MANIFEST_NAME, FP_MANIFEST_SCHEMA, INGEST_MANIFEST_SCHEMA,
    LOCK_DIR, PIPELINE_LOCK_NAME, SHINGLE_N, SOURCE_PDF_DIR, DataPathError, _is_link,
    check_rel_path_syntax, file_sha256, is_blank_ink, load_registry, safe_source_path,
    shingle_hashes, valid_ink_ratio,
)

__all__ = [
    "EngineResult", "ExtractionConfig", "IncompleteError", "Interrupted", "LockedError", "PageText",
    "ProcessReport", "ReplaceError", "SourceText", "build_fingerprints", "load_page", "process_source",
    "register_pdf", "save_page", "write_fingerprints",
]

PAGE_RECORD_SCHEMA = "teps-page-record/2"
REPLACE_ATTEMPTS = 8                       # ~3.6 s total back-off
_FAULT_HOOK: Callable[[str], None] | None = None   # tests only: raise at named points to simulate crashes


def _fault(point: str) -> None:
    if _FAULT_HOOK is not None:
        _FAULT_HOOK(point)


class IncompleteError(ValueError):
    """The build does not cover all registered text; nothing was finalized."""


class Interrupted(RuntimeError):
    """Raised by an extraction function to signal an interrupted run."""


class ReplaceError(OSError):
    """An atomic replace kept failing (e.g. the target was held open on Windows). The previous file
    is intact and the temporary file was removed."""


# ------------------------------------------------------------------ data model

@dataclass
class EngineResult:
    status: str            # ok | empty | failed
    text: str = ""
    error: str = ""

    def words(self) -> int:
        return len(self.text.split()) if self.status == "ok" else 0


@dataclass
class PageText:
    page: int
    engines: dict[str, EngineResult] = field(default_factory=dict)
    ink_ratio: float | None = None            # fraction of ink pixels measured on the page image

    @property
    def status(self) -> str:
        if not self.engines:
            return "failed"
        st = [e.status for e in self.engines.values()]
        if any(s not in ("ok", "empty", "failed") for s in st) or "failed" in st:
            return "failed"
        if not valid_ink_ratio(self.ink_ratio):    # NaN/inf/negative/>1/non-number: bad measurement
            return "failed"
        if any(e.status == "ok" and e.words() > 0 for e in self.engines.values()):
            return "ok"
        if all(s == "empty" for s in st) and is_blank_ink(self.ink_ratio):
            return "blank"
        return "failed"                            # no words and no valid blank evidence


@dataclass
class SourceText:
    source_sha256: str
    page_count: int
    pages: list[PageText]


@dataclass
class ExtractionConfig:
    """What produced a checkpoint. Any change of version, engine version or setting changes the
    hash, and checkpoints with another hash are not reused (D6)."""
    pipeline_version: str
    engine_versions: dict[str, str]
    settings: dict

    def as_record(self) -> dict:
        return {"pipeline_version": self.pipeline_version, "engine_versions": dict(sorted(self.engine_versions.items())),
                "settings": self.settings}

    @property
    def hash(self) -> str:
        return hashlib.sha256(_canonical(self.as_record())).hexdigest()


# ------------------------------------------------------------------ helpers

def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical(obj: dict) -> bytes:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _fsync_dir(d: Path) -> None:
    """Make a rename durable on POSIX. Windows cannot open directories this way; NTFS journals the
    rename metadata, so this is a documented no-op there (D9)."""
    if os.name == "nt":
        return
    try:
        fd = os.open(d, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass                                   # some filesystems do not support directory fsync
    finally:
        os.close(fd)


def _replace_with_retry(tmp: Path, dst: Path) -> None:
    last: Exception | None = None
    for i in range(REPLACE_ATTEMPTS):
        try:
            os.replace(tmp, dst)
            return
        except PermissionError as e:           # Windows: target open by guard/antivirus/editor
            last = e
            time.sleep(min(1.0, 0.05 * (2 ** i)))
    raise ReplaceError(f"could not replace {dst} after {REPLACE_ATTEMPTS} attempts "
                       f"(file held open by another program?): {last}")


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:12]}.tmp")
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        _fault(f"atomic:before_replace:{path.name}")
        _replace_with_retry(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    _fsync_dir(path.parent)


def _pipeline_lock(data_dir: Path) -> ProcessLock:
    return ProcessLock(data_dir / LOCK_DIR / PIPELINE_LOCK_NAME, "pipeline")


def default_page_counter(pdf: Path) -> int:
    import pymupdf  # PyMuPDF (official module name; `fitz` is deprecated); tests inject their own counter
    with pymupdf.open(pdf) as doc:
        return doc.page_count


# ------------------------------------------------------------------ S0 registry

def register_pdf(data_dir: str | Path, pdf: str | Path, kind: str, *,
                 page_counter: Callable[[Path], int] = default_page_counter, replace: bool = False,
                 lock_wait_s: float = 0.0, recover_stale_lock: bool = False) -> dict:
    """Bind a PDF file to its SHA-256 and page count. `replace=True` re-registers a PDF whose
    file changed (new hash); its old fingerprints then stop covering it until rebuilt."""
    data_dir = Path(data_dir)
    if kind not in ("reading", "vocabulary"):
        raise ValueError("kind must be reading or vocabulary")
    pdf = Path(pdf)
    try:
        rel = pdf.absolute().relative_to(data_dir.absolute()).as_posix()
    except ValueError:
        raise DataPathError(f"{pdf} is not inside {data_dir}") from None
    real = safe_source_path(data_dir, rel)                   # D8: syntax, symlinks, containment
    rel = real.relative_to(data_dir.resolve()).as_posix()    # canonical spelling (Windows case)
    check_rel_path_syntax(rel)
    with _pipeline_lock(data_dir).acquire(wait_s=lock_wait_s, recover_stale=recover_stale_lock):
        path = data_dir / "ingest" / "manifest.json"
        if path.exists():
            load_registry(data_dir)                          # refuse to extend an invalid registry
            reg = json.loads(path.read_text(encoding="utf-8"))
        else:
            reg = {"schema": INGEST_MANIFEST_SCHEMA, "sources": []}
        sha = file_sha256(real)
        n = page_counter(real)
        if not isinstance(n, int) or isinstance(n, bool) or n < 1:
            raise ValueError("page counter returned an invalid page count")
        st = real.stat()
        if file_sha256(real) != sha:
            raise ValueError(f"{rel} changed while it was being registered; retry")
        entry = {"source_sha256": sha, "path": rel, "kind": kind, "page_count": n,
                 "size": st.st_size, "mtime_ns": st.st_mtime_ns, "registered_at": _now()}
        same_path = [e for e in reg["sources"] if e["path"].lower() == rel.lower()]
        if any(e["source_sha256"] == sha and e["path"].lower() != rel.lower() for e in reg["sources"]):
            raise ValueError("identical PDF already registered under another path")
        if same_path:
            if same_path[0]["source_sha256"] == sha:
                same_path[0].update(size=st.st_size, mtime_ns=st.st_mtime_ns)   # touched only
            elif not replace:
                raise ValueError(f"{rel} is registered with a different hash; pass replace=True")
            else:
                reg["sources"] = [e for e in reg["sources"] if e["path"].lower() != rel.lower()] + [entry]
        else:
            reg["sources"].append(entry)
        _write_atomic(path, json.dumps(reg, indent=2).encode("utf-8"))
    return entry


# ------------------------------------------------------------------ S5a checkpoints

def _page_path(data_dir: Path, sha: str, page: int) -> Path:
    return data_dir / "ingest" / "pages" / sha / f"p{page:05d}.json"


def save_page(data_dir: Path, sha: str, p: PageText, config: ExtractionConfig) -> None:
    """Write one checkpoint. Callers outside process_source must hold the pipeline lock."""
    body = {"schema": PAGE_RECORD_SCHEMA, "source_sha256": sha, "page": p.page,
            "status": p.status, "ink_ratio": p.ink_ratio if valid_ink_ratio(p.ink_ratio) else repr(p.ink_ratio),
            "saved_at": _now(), "config": config.as_record(), "config_hash": config.hash,
            "engines": {k: {"status": e.status, "text": e.text, "error": e.error} for k, e in sorted(p.engines.items())}}
    body["record_sha256"] = hashlib.sha256(_canonical(body)).hexdigest()
    _write_atomic(_page_path(Path(data_dir), sha, p.page),
                  json.dumps(body, ensure_ascii=False, indent=1).encode("utf-8"))


def _read_checkpoint(data_dir: Path, sha: str, page: int) -> tuple[PageText, str] | None:
    """(page, config_hash) of a valid checkpoint, or None if missing, corrupt, tampered or for
    another source/page."""
    try:
        body = json.loads(_page_path(data_dir, sha, page).read_text(encoding="utf-8"))
        digest = body.pop("record_sha256")
        if hashlib.sha256(_canonical(body)).hexdigest() != digest:
            return None
        if (body.get("schema") != PAGE_RECORD_SCHEMA or body.get("source_sha256") != sha
                or body.get("page") != page or not isinstance(body.get("config_hash"), str)):
            return None
        ink = body.get("ink_ratio")
        p = PageText(page, {k: EngineResult(v["status"], v.get("text", ""), v.get("error", ""))
                            for k, v in body["engines"].items()},
                     ink if valid_ink_ratio(ink) else float("nan"))
        if p.status != body.get("status"):
            return None
        return p, body["config_hash"]
    except Exception:
        return None


def load_page(data_dir: Path, sha: str, page: int, config: ExtractionConfig) -> PageText | None:
    """A valid checkpoint produced with exactly this config, else None."""
    got = _read_checkpoint(Path(data_dir), sha, page)
    return got[0] if got and got[1] == config.hash else None


@dataclass
class ProcessReport:
    reused: list[int] = field(default_factory=list)
    extracted: list[int] = field(default_factory=list)
    reextracted_config_changed: list[int] = field(default_factory=list)
    failed: list[int] = field(default_factory=list)
    interrupted_at: int | None = None

    @property
    def complete(self) -> bool:
        return self.interrupted_at is None and not self.failed


def process_source(data_dir: str | Path, sha: str, extract: Callable[[int], PageText],
                   config: ExtractionConfig, *, lock_wait_s: float = 0.0,
                   recover_stale_lock: bool = False) -> ProcessReport:
    """Extract every page of a registered source. A checkpoint is reused only if it is valid, final
    (ok/blank) and was produced with the same config hash; failed, missing, corrupt or
    other-config pages are extracted again. `Interrupted` stops cleanly; nothing is finalized."""
    data_dir = Path(data_dir)
    with _pipeline_lock(data_dir).acquire(wait_s=lock_wait_s, recover_stale=recover_stale_lock):
        entry = load_registry(data_dir).get(sha)
        if entry is None:
            raise ValueError(f"source {sha[:12]} is not registered")
        rep = ProcessReport()
        for n in range(1, entry["page_count"] + 1):
            got = _read_checkpoint(data_dir, sha, n)
            if got and got[1] == config.hash and got[0].status in ("ok", "blank"):
                rep.reused.append(n)
                continue
            try:
                p = extract(n)
            except Interrupted:
                rep.interrupted_at = n
                return rep
            if p.page != n:
                raise ValueError(f"extract({n}) returned page {p.page}")
            save_page(data_dir, sha, p, config)
            if p.status not in ("ok", "blank"):
                rep.failed.append(n)
            elif got and got[1] != config.hash:
                rep.reextracted_config_changed.append(n)
            else:
                rep.extracted.append(n)
        return rep


# ------------------------------------------------------------------ S5b finalize

def validate_sources(sources: list[SourceText], registered: dict[str, int] | None) -> list[str]:
    """All completeness problems (empty list = complete)."""
    problems: list[str] = []
    seen: set[str] = set()
    for s in sources:
        tag = s.source_sha256[:12]
        if s.source_sha256 in seen:
            problems.append(f"{tag}: source listed twice")
        seen.add(s.source_sha256)
        nums = sorted(p.page for p in s.pages)
        if s.page_count < 1 or nums != list(range(1, s.page_count + 1)):
            problems.append(f"{tag}: pages {nums[:5]}{'...' if len(nums) > 5 else ''} do not cover 1..{s.page_count} exactly once")
        for p in s.pages:
            if p.status not in ("ok", "blank"):
                problems.append(f"{tag} p{p.page}: extraction failed or no valid blank evidence "
                                f"(engines={ {k: e.status for k, e in p.engines.items()} }, ink={p.ink_ratio!r})")
        if registered is not None and s.source_sha256 in registered and registered[s.source_sha256] != s.page_count:
            problems.append(f"{tag}: page_count {s.page_count} != registered {registered[s.source_sha256]}")
    if registered is not None:
        for sha in registered:
            if sha not in seen:
                problems.append(f"{sha[:12]}: registered source missing from this build")
        for sha in seen - set(registered):
            problems.append(f"{sha[:12]}: not registered")
    if not sources:
        problems.append("no sources given")
    return problems


def compute_fingerprints(sources: list[SourceText]) -> set[str]:
    """Every engine's text, per page and joined across pages (passages spanning a break)."""
    fps: set[str] = set()
    for s in sources:
        names = sorted({k for p in s.pages for k in p.engines})
        for p in s.pages:
            for e in p.engines.values():
                if e.status == "ok":
                    fps |= shingle_hashes(e.text)
        for k in names:
            joined = "\n".join((p.engines[k].text if k in p.engines and p.engines[k].status == "ok" else "")
                               for p in sorted(s.pages, key=lambda p: p.page))
            fps |= shingle_hashes(joined)
    return fps


def _manifest(sources: list[SourceText], body: bytes, fps: list[str]) -> dict:
    return {
        "schema": FP_MANIFEST_SCHEMA, "status": "complete", "created_at": _now(),
        "shingle_n": SHINGLE_N, "fingerprint_count": len(fps),
        "fingerprints_sha256": hashlib.sha256(body).hexdigest(),
        "note": "verification record written by pipeline/fingerprints.py; not a proof of completeness",
        "sources": [
            {"source_sha256": s.source_sha256, "page_count": s.page_count, "status": "complete",
             "pages": [{"page": p.page, "status": p.status, "ink_ratio": p.ink_ratio,
                        "engines": {k: {"status": e.status, "words": e.words()} for k, e in sorted(p.engines.items())}}
                       for p in sorted(s.pages, key=lambda p: p.page)]}
            for s in sources
        ],
    }


def _finalize(data_dir: Path, sources: list[SourceText], recover_stale_lock: bool) -> dict:
    """Caller holds the pipeline lock. Validation failures change nothing and leave no marker.
    Any failure after validation keeps the marker (state 'aborted') so the guard keeps blocking
    until a rerun with recover_stale_lock=True."""
    guard_dir = data_dir / "guard"
    marker = ProcessLock(guard_dir / FP_LOCK_NAME, "fingerprint-finalize")
    marker.acquire(recover_stale=recover_stale_lock)
    try:
        registered = None
        if (data_dir / "ingest").exists():
            registered = {sha: e["page_count"] for sha, e in load_registry(data_dir).items()}
        problems = validate_sources(sources, registered)
        if problems:
            raise IncompleteError("; ".join(problems[:10]) + (f" (+{len(problems) - 10} more)" if len(problems) > 10 else ""))
        fps = sorted(compute_fingerprints(sources))
        if not fps:
            raise IncompleteError("build produced no fingerprints")
        body = ("\n".join(fps) + "\n").encode("ascii")
        manifest_bytes = json.dumps(_manifest(sources, body, fps), indent=2, allow_nan=False).encode("utf-8")
    except BaseException:
        marker.release()
        raise
    try:
        _fault("finalize:before_fingerprints_replace")
        _write_atomic(guard_dir / "fingerprints.txt", body)
        _fault("finalize:after_fingerprints_replace")
        _write_atomic(guard_dir / FP_MANIFEST_NAME, manifest_bytes)
        _fault("finalize:after_manifest_replace")
    except BaseException as e:
        marker.mark_aborted(f"{type(e).__name__}: {e}")
        raise
    marker.release()
    return json.loads(manifest_bytes)


def write_fingerprints(data_dir: str | Path, sources: list[SourceText], *,
                       recover_stale_lock: bool = False, lock_wait_s: float = 0.0) -> dict:
    """Validate, then atomically finalize fingerprints.txt + manifest. Returns the manifest."""
    data_dir = Path(data_dir)
    with _pipeline_lock(data_dir).acquire(wait_s=lock_wait_s, recover_stale=recover_stale_lock):
        return _finalize(data_dir, sources, recover_stale_lock)


def build_fingerprints(data_dir: str | Path, config: ExtractionConfig, *,
                       recover_stale_lock: bool = False, lock_wait_s: float = 0.0) -> dict:
    """Finalize from checkpoints of ALL registered sources produced with `config`. Refuses if any
    page is missing, failed, corrupt, without valid blank evidence, or from another config."""
    data_dir = Path(data_dir)
    with _pipeline_lock(data_dir).acquire(wait_s=lock_wait_s, recover_stale=recover_stale_lock):
        registry = load_registry(data_dir)
        sources, missing, stale = [], [], []
        for sha, e in registry.items():
            pages = []
            for n in range(1, e["page_count"] + 1):
                got = _read_checkpoint(data_dir, sha, n)
                if got is None:
                    missing.append(f"{sha[:12]} p{n}")
                elif got[1] != config.hash:
                    stale.append(f"{sha[:12]} p{n}")
                else:
                    pages.append(got[0])
            sources.append(SourceText(sha, e["page_count"], pages))
        if missing or stale:
            parts = []
            if missing:
                parts.append(f"{len(missing)} page(s) without a valid checkpoint: " + ", ".join(missing[:10])
                             + ("..." if len(missing) > 10 else ""))
            if stale:
                parts.append(f"{len(stale)} page(s) extracted with a different config: " + ", ".join(stale[:10])
                             + ("..." if len(stale) > 10 else "") + " (rerun process_source with the current config)")
            raise IncompleteError("; ".join(parts))
        return _finalize(data_dir, sources, recover_stale_lock)
