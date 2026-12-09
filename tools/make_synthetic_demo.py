"""Build a synthetic demo of the app (invented text only) in a new folder outside the repository.

Everything comes from the synthetic builders the tests use (`tests/docx_synth.py`, `tests/docx_structure_synth.py`,
`tests/docx_normalize_synth.py`): no real DOCX, configuration, profile, staging, analysis or learning record is read.
The folder gets:
    config.json, profile.json   synthetic S2 directive configuration and S3 class profile (for the preview screen)
    demo.docx                   a synthetic DOCX to upload on the preview screen (shows a draft group)
    docx_root/                  the synthetic document staged with the Registry v2 flow (test mode)
    ai-analysis.json            a synthetic offline AI analysis ("AI 작성 · 검토 전"; one item needs_review)
    records/                    empty practice records and vocabulary directory
and prints the environment for `tools/start_docx_preview.py`. With `--serve` it sets that environment for this
process and starts the launcher (`--provisional`), so the practice page opens in DOCX-mark provisional mode.

usage: python tools/make_synthetic_demo.py <new folder outside the repository> [--serve]
Run it from the repository root with the backend Python (pytest must be importable: the builders live in tests/).
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC = "src_docx_synthetic"
ACTOR = "user:demo"


def build(target: Path) -> dict[str, str]:
    for k in ("TEPS_DATA_DIR", "TEPS_DOCX_DATA_DIR"):
        os.environ.pop(k, None)
    sys.path.insert(0, str(REPO))
    import pipeline.docx_workspace as dw
    dw._git_config = lambda key: None             # never read the repository's teps.dataDir / docxDataDir settings
    from backend import practice as P
    from pipeline.docx_candidates import build_staging_records, run_document
    from pipeline.docx_workspace import DocxWorkspace
    from tests import docx_normalize_synth as Z
    from tests import docx_structure_synth as T
    from tests import docx_synth as S
    from tests.test_backend_ai_analysis import item_for
    from tests.test_docx_candidates import _s3

    root = target / "docx_root"
    root.mkdir()
    (target / "src").mkdir()
    pd, nd = _s3(target / "src")
    with DocxWorkspace(root, SRC, test_mode=True) as w:
        w.confirm_plan(w.compute_plan(run_document(pd, nd.groups)), actor=ACTOR)
        recs = build_staging_records(nd.groups, w.registry, 1)
        passages = {}
        for r in recs:
            if r["record_type"] == "reading_passage":
                passages[r["item"]["passage_id"]] = r["item"]
                w.write_staging_record(r, 1)
            else:
                w.write_staging_record(r, 1, passages[r["item"]["passage_id"]])
    (target / "config.json").write_bytes(T.config_bytes())
    (target / "profile.json").write_bytes(Z.profile_bytes())
    src_docx = next((target / "src").glob("*.docx"))
    (target / "demo.docx").write_bytes(src_docx.read_bytes())
    P._CACHE.clear()
    ps = P.load_practice_set(root, SRC)
    items = {}
    for i, q in enumerate(ps.questions):
        over = {"status": "needs_review", "review_reasons": ["evidence_insufficient"]} if i == len(ps.questions) - 1 \
            and len(ps.questions) > 1 else {}
        items[q["question_id"]] = item_for(ps, q, **over)
    (target / "ai-analysis.json").write_text(json.dumps(
        {"schema": "teps-ai-analysis/1", "source_id": SRC,
         "generator": {"kind": "ai", "by": "synthetic demo", "model": "none", "created_at": "synthetic"},
         "items": items}, ensure_ascii=False, indent=1), encoding="utf-8")
    (target / "records").mkdir()
    return {"TEPS_DOCX_CONFIG": str(target / "config.json"), "TEPS_DOCX_PROFILE": str(target / "profile.json"),
            "TEPS_PRACTICE_DOCX_ROOT": str(root), "TEPS_PRACTICE_SOURCE_ID": SRC,
            "TEPS_AI_ANALYSIS": str(target / "ai-analysis.json"), "TEPS_PRACTICE_RECORDS": str(target / "records"),
            "TEPS_REVIEW_ACTOR": ACTOR}


def main(argv: list[str]) -> int:
    if not argv or len(argv) > 2 or (len(argv) == 2 and argv[1] != "--serve"):
        print("usage: python tools/make_synthetic_demo.py <new folder outside the repository> [--serve]",
              file=sys.stderr)
        return 2
    target = Path(argv[0]).resolve()
    try:
        target.relative_to(REPO)
        print("the demo folder must be outside the repository", file=sys.stderr)
        return 2
    except ValueError:
        pass
    if target.exists() and any(target.iterdir()):
        print("the demo folder must be new or empty (nothing is overwritten)", file=sys.stderr)
        return 2
    target.mkdir(parents=True, exist_ok=True)
    env = build(target)
    print("Synthetic demo built in", target)
    print("Environment for tools/start_docx_preview.py:")
    for k, v in env.items():
        print(f"  {k}={v}")
    print("Preview screen: upload demo.docx with source id", SRC)
    if len(argv) == 2:
        os.environ.update(env)
        sys.path.insert(0, str(REPO / "tools"))
        import start_docx_preview
        return start_docx_preview.main(["--provisional"])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
