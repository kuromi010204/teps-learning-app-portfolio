"""The synthetic demo builder (tools/make_synthetic_demo.py) makes a runnable demo from invented text only, in a new
folder outside the repository, and refuses to overwrite or to write inside the repository."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tools"))
import make_synthetic_demo as M  # noqa: E402


def test_builds_a_consistent_demo(tmp_path, monkeypatch, capsys):
    import pipeline.docx_workspace as dw
    monkeypatch.delenv("TEPS_DATA_DIR", raising=False)
    monkeypatch.setattr(dw, "_git_config", dw._git_config)        # the builder patches it; restored afterwards
    target = tmp_path / "demo"
    assert M.main([str(target)]) == 0
    out = capsys.readouterr().out
    for name in ("config.json", "profile.json", "demo.docx", "ai-analysis.json"):
        assert (target / name).is_file()
    assert (target / "records").is_dir() and not any((target / "records").iterdir())
    assert "TEPS_PRACTICE_DOCX_ROOT=" in out and "TEPS_AI_ANALYSIS=" in out
    from backend import ai_analysis as AI
    from backend import practice as P
    P._CACHE.clear()
    ps = P.load_practice_set(target / "docx_root", M.SRC)
    s = AI.summary(target / "ai-analysis.json", ps)
    assert s["counts"]["invalid"] == 0 and s["counts"]["stale"] == 0 and s["counts"]["absent"] == 0
    assert s["counts"]["needs_review"] == 1 and s["counts"]["analysed"] == len(ps.questions) - 1
    doc = json.loads((target / "ai-analysis.json").read_text(encoding="utf-8"))
    assert doc["generator"]["by"] == "synthetic demo"


def test_refuses_inside_the_repository_or_a_non_empty_folder(tmp_path, capsys):
    assert M.main([str(REPO / "demo_should_not_exist")]) == 2
    assert not (REPO / "demo_should_not_exist").exists()
    busy = tmp_path / "busy"
    busy.mkdir()
    (busy / "keep.txt").write_text("x", encoding="utf-8")
    assert M.main([str(busy)]) == 2
    assert sorted(p.name for p in busy.iterdir()) == ["keep.txt"]
    assert M.main([]) == 2 and M.main([str(tmp_path / "x"), "--other"]) == 2
