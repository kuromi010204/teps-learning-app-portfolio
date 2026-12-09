"""Append-only, immutable storage of user verification attestations (design R-4, decision S-08).

File: <data_dir>/ingest/s4/<source_id>/attestations.jsonl, one canonical JSON line per attestation, next to the
decision log. Write it under the pipeline lock (`S4Workspace.record_attestation`).

Contract:
- lines are only appended, never rewritten or deleted;
- every line must be the canonical form of a valid attestation whose `attestation_id` matches its content;
  `read_attestations` refuses the whole file otherwise (a changed attestation cannot pass as the original);
- appending an attestation already present is a no-op (False); `supersedes` must name an earlier attestation;
- the file is separate from the decision log: recording an attestation writes no decision, changes no record
  and approves nothing.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from contracts.attestation import AttestationError, attestation_problems, canonical_line
from pipeline.s4_registry import validate_source_id

__all__ = ["append_attestation", "attestation_path", "read_attestations"]


def attestation_path(data_dir: str | Path, source_id: str) -> Path:
    return Path(data_dir) / "ingest" / "s4" / validate_source_id(source_id) / "attestations.jsonl"


def read_attestations(path: str | Path) -> list[dict]:
    path = Path(path)
    if not path.exists():
        return []
    raw = path.read_bytes()
    if raw and not raw.endswith(b"\n"):
        raise AttestationError(f"{path}: last line is incomplete")
    out, ids = [], set()
    for n, line in enumerate(raw.split(b"\n")[:-1] if raw else [], start=1):
        try:
            a = json.loads(line.decode("utf-8"))
        except Exception as x:
            raise AttestationError(f"{path}: line {n} is not JSON ({x})")
        if not isinstance(a, dict) or canonical_line(a) != line:
            raise AttestationError(f"{path}: line {n} is not in canonical form")
        errs = attestation_problems(a)
        if errs:
            raise AttestationError(f"{path}: line {n}: " + "; ".join(errs))
        if a["attestation_id"] in ids:
            raise AttestationError(f"{path}: line {n}: {a['attestation_id']} appears twice")
        if "supersedes" in a and a["supersedes"] not in ids:
            raise AttestationError(f"{path}: line {n}: supersedes an attestation not recorded before it")
        if a["scope"]["source_id"] != path.parent.name:
            raise AttestationError(f"{path}: line {n}: attestation of another source")
        ids.add(a["attestation_id"])
        out.append(a)
    return out


def append_attestation(path: str | Path, attestation: dict) -> bool:
    """Append one attestation; False if the identical attestation is already recorded."""
    path = Path(path)
    errs = attestation_problems(attestation)
    if errs:
        raise AttestationError("invalid attestation: " + "; ".join(errs))
    if attestation["scope"]["source_id"] != path.parent.name:
        raise AttestationError("the attestation's scope.source_id is not this source")
    existing = read_attestations(path)
    ids = {a["attestation_id"] for a in existing}
    if attestation["attestation_id"] in ids:
        return False
    if "supersedes" in attestation and attestation["supersedes"] not in ids:
        raise AttestationError("supersedes names an attestation that is not recorded")
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "ab") as f:
        f.write(canonical_line(attestation) + b"\n")
        f.flush()
        os.fsync(f.fileno())
    return True
