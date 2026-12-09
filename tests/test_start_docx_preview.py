"""tools/start_docx_preview.py (one-click local launcher for the DOCX preview screen). Standard library only
(runs in CI); nothing here starts a server or opens a browser."""

from __future__ import annotations

import ast
from pathlib import Path

from tools import start_docx_preview as L

SRC = Path(L.__file__).read_text(encoding="utf-8")


def test_localhost_only():
    assert (L.HOST, L.PORT, L.URL) == ("127.0.0.1", 8000, "http://127.0.0.1:8000/docx/preview")
    assert "0.0.0.0" not in SRC and "reload" not in SRC
    calls = [n for n in ast.walk(ast.parse(SRC)) if isinstance(n, ast.Call)
             and getattr(n.func, "attr", None) == "run" and getattr(n.func.value, "id", None) == "uvicorn"]
    assert len(calls) == 1
    kw = {k.arg: k.value for k in calls[0].keywords}
    assert isinstance(kw["host"], ast.Name) and kw["host"].id == "HOST"
    assert isinstance(kw["port"], ast.Name) and kw["port"].id == "PORT"


def test_defaults_are_the_candidate_paths_and_env_overrides():
    assert L.settings({}) == {
        "TEPS_DOCX_CONFIG": r"C:\teps-local\real-config\directive-config.candidate.json",
        "TEPS_DOCX_PROFILE": r"C:\teps-local\real-config\class-profile.candidate.json"}
    s = L.settings({"TEPS_DOCX_CONFIG": "a.json", "TEPS_DOCX_PROFILE": "b.json"})
    assert s == {"TEPS_DOCX_CONFIG": "a.json", "TEPS_DOCX_PROFILE": "b.json"}


def test_problems_are_reported_and_block_the_start(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(L, "port_in_use", lambda *a, **k: False)
    monkeypatch.setattr(L, "dependencies_ok", lambda: True)
    cfg, prof = tmp_path / "c.json", tmp_path / "p.json"
    cfg.write_text("{}"); prof.write_text("{}")
    assert L.problems({"TEPS_DOCX_CONFIG": str(cfg), "TEPS_DOCX_PROFILE": str(prof)}) == []
    found = L.problems({"TEPS_DOCX_CONFIG": str(tmp_path / "missing.json"), "TEPS_DOCX_PROFILE": str(prof)})
    assert len(found) == 1 and found[0].startswith("TEPS_DOCX_CONFIG: file not found")
    monkeypatch.setattr(L, "dependencies_ok", lambda: False)
    monkeypatch.setattr(L, "port_in_use", lambda *a, **k: True)
    assert len(L.problems({"TEPS_DOCX_CONFIG": str(cfg), "TEPS_DOCX_PROFILE": str(prof)})) == 2
    monkeypatch.setattr(L, "port_in_use", lambda *a, **k: False)
    monkeypatch.setenv("TEPS_DOCX_CONFIG", str(tmp_path / "missing.json"))
    assert L.main(["--no-browser"]) == 1
    assert "Cannot start" in capsys.readouterr().out


def test_running_teps_server_is_reused_not_restarted(monkeypatch, capsys):
    """B25: port 8000 held by a TEPS practice server -> open its page, start nothing, exit 0."""
    opened = []
    monkeypatch.setattr(L, "port_in_use", lambda *a, **k: True)
    monkeypatch.setattr(L, "teps_server_running", lambda *a, **k: True)
    monkeypatch.setattr(L.webbrowser, "open", opened.append)
    monkeypatch.setattr(L, "problems", lambda s: (_ for _ in ()).throw(AssertionError("must not get this far")))
    assert L.main(["--provisional"]) == 0
    assert opened == [L.PROVISIONAL_URL] and "이미 실행 중" in capsys.readouterr().out
    assert L.main(["--no-browser"]) == 0 and opened == [L.PROVISIONAL_URL]


def test_port_held_by_another_program_is_explained(monkeypatch, capsys):
    opened = []
    monkeypatch.setattr(L, "port_in_use", lambda *a, **k: True)
    monkeypatch.setattr(L, "teps_server_running", lambda *a, **k: False)
    monkeypatch.setattr(L.webbrowser, "open", opened.append)
    assert L.main(["--provisional"]) == 1
    out = capsys.readouterr().out
    assert opened == [] and "8000번 포트를 다른 프로그램이 쓰고 있어" in out


def test_browser_opens_only_when_the_page_answers(monkeypatch, capsys):
    answers = iter([False, False, True])
    opened = []
    monkeypatch.setattr(L, "page_ready", lambda url: next(answers))
    monkeypatch.setattr(L.webbrowser, "open", opened.append)
    L._open_when_ready(L.PRACTICE_URL, tries=5, wait=0)
    assert opened == [L.PRACTICE_URL]
    monkeypatch.setattr(L, "page_ready", lambda url: False)
    L._open_when_ready(L.PRACTICE_URL, tries=3, wait=0)
    assert opened == [L.PRACTICE_URL] and "브라우저를 열지 않았습니다" in capsys.readouterr().out


def test_teps_server_check_needs_the_practice_api_answer():
    import socket
    with socket.socket() as s:              # a free port nobody answers on
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    assert L.teps_server_running(port=port) is False
    assert 'body.get("api") == "teps-backend-practice/1"' in SRC


def test_bad_arguments():
    assert L.main(["--public"]) == 2
