"""Admin service, first vertical slice: DOCX ingest preview.

One DOCX goes through the existing parser stages S1 (`open_package` + `parse_package`), S2 (`build_structure`)
and S3 (`normalize_groups`), and the result comes back as one JSON-serialisable response. This module holds no
parser logic: it only calls the pipeline, copies its results and counts them. Nothing is written anywhere (no
database, no file).

Fail-closed rules kept from the pipeline:
- a group that S2 or S3 turned into a draft stays a draft; its `draft` and every `draft_reasons` entry are
  copied unchanged, and it carries no passage or question records;
- a stage that refuses the whole input gives `status: "blocked"` with the stage and its code only (codes are
  fixed ASCII words; no document text, path or exception message is returned).
"""

from __future__ import annotations

import json
import sys
from collections import Counter

from pipeline.docx_normalize import DocxProfileError, load_class_profile, normalize_groups
from pipeline.docx_package import DocxBlockError, DocxParserInternalError, open_package
from pipeline.docx_parser import parse_package
from pipeline.docx_structure import DocxConfigError, build_structure, load_directive_config
from pipeline.s4_registry import RegistryError, validate_source_id

API = "teps-backend-docx-preview/1"
STATUS_OK = "ok"
STATUS_BLOCKED = "blocked"
GROUP_NORMAL = "normal"
GROUP_DRAFT = "draft"


def _blocked(stage: str, code: str) -> dict:
    return {"api": API, "status": STATUS_BLOCKED, "error": {"stage": stage, "code": code},
            "document": None, "summary": None, "structure_violations": [], "groups": []}


def _reason_key(r: dict) -> str:
    return f"{r['code']}|{r['detail']}"


def preview_docx(docx_path, config_path, profile_path, source_id: str, *,
                 expected_sha256: str | None = None) -> dict:
    """Run S1→S2→S3 on one DOCX and return the preview response (see module docstring)."""
    try:
        validate_source_id(source_id)
    except RegistryError:
        return _blocked("input", "source_id_invalid")
    try:
        config = load_directive_config(config_path)
    except DocxConfigError as e:
        return _blocked("s2_config", e.code)
    try:
        profile = load_class_profile(profile_path)
    except DocxProfileError as e:
        return _blocked("s3_profile", e.code)

    stage = "s1"
    try:
        parsed = parse_package(open_package(docx_path, expected_sha256=expected_sha256))
        stage = "s2"
        sdoc = build_structure(parsed, config)
        stage = "s3"
        ndoc = normalize_groups(parsed, sdoc, profile, source_id)
    except DocxBlockError as e:
        return _blocked(stage, e.full_code)
    except DocxParserInternalError as e:
        return _blocked(stage, f"internal:{e.code}")
    except Exception:  # noqa: BLE001 - fail closed without leaking a message
        return _blocked(stage, "internal:unexpected")

    if len(ndoc.groups) != len(sdoc.groups):
        return _blocked("backend", "group_count_mismatch")

    groups, by_stage, reasons, by_class = [], Counter(), Counter(), Counter()
    for s2g, ng in zip(sdoc.groups, ndoc.groups):
        if s2g.group_ordinal != ng.group_ordinal:
            return _blocked("backend", "group_order_mismatch")
        d = ng.to_dict()
        if ng.draft is None:
            status, draft_stage = GROUP_NORMAL, None
        else:
            status, draft_stage = GROUP_DRAFT, ("s2" if s2g.draft is not None else "s3")
            by_stage[draft_stage] += 1
            reasons[_reason_key(ng.draft)] += 1
        by_class[f"{ng.directive_class}|{status}"] += 1
        groups.append({"group_ordinal": d["group_ordinal"], "status": status, "draft_stage": draft_stage,
                       "directive_class": d["directive_class"], "question_count": len(s2g.questions),
                       "paragraph_index_range": d["paragraph_index_range"],
                       "group_fingerprint": d["group_fingerprint"], "draft": d["draft"],
                       "draft_reasons": d["draft_reasons"], "passage": d["passage"], "questions": d["questions"]})

    drafts = sum(by_stage.values())
    return {
        "api": API,
        "status": STATUS_OK,
        "error": None,
        "document": {"source_sha256": parsed.source_sha256, "byte_size": parsed.byte_size,
                     "document_fingerprint": parsed.document_fingerprint,
                     "paragraph_count": parsed.paragraph_count, "parser_version": parsed.parser_version,
                     "config_sha256": sdoc.config_sha256, "profile_sha256": ndoc.profile_sha256},
        "summary": {"groups": len(groups), "normal_groups": len(groups) - drafts, "draft_groups": drafts,
                    "draft_groups_by_stage": dict(sorted(by_stage.items())),
                    "representative_draft_reasons": dict(sorted(reasons.items())),
                    "groups_by_class_and_status": dict(sorted(by_class.items())),
                    "questions": sum(len(g.questions) for g in sdoc.groups),
                    "question_records": sum(len(g["questions"]) for g in groups),
                    "structure_violations": len(sdoc.structure_violations)},
        "structure_violations": sdoc.to_dict()["structure_violations"],
        "groups": groups,
    }


def main(argv: list[str] | None = None) -> int:
    """`python -m backend.docx_preview DOCX CONFIG PROFILE SOURCE_ID` prints the response as JSON.
    Exit code 0 when status is ok (drafts included), 1 when blocked, 2 on bad usage."""
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 4:
        print("usage: python -m backend.docx_preview DOCX CONFIG PROFILE SOURCE_ID", file=sys.stderr)
        return 2
    res = preview_docx(*args)
    sys.stdout.write(json.dumps(res, ensure_ascii=False, sort_keys=True) + "\n")
    return 0 if res["status"] == STATUS_OK else 1


if __name__ == "__main__":
    sys.exit(main())
