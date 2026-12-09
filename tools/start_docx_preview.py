"""One-click local launcher for the DOCX preview screen.

Starts the backend (FastAPI) on 127.0.0.1:8000 only - this computer, not the network - and opens
http://127.0.0.1:8000/docx/preview in the default browser once the server answers. Stop it with Ctrl+C or by
closing its window.

Settings (defaults are the current local candidate files; an environment variable of the same name overrides):
    TEPS_DOCX_CONFIG    S2 directive configuration
    TEPS_DOCX_PROFILE   S3 class profile
Practice page (http://127.0.0.1:8000/practice): `--practice` opens it instead of the preview, `--provisional` opens
its separate DOCX-mark provisional scoring mode (/practice?mode=provisional). Both need
    TEPS_PRACTICE_DOCX_ROOT   the DOCX data root with staged questions (no default)
    TEPS_PRACTICE_SOURCE_ID   the source to practise (no default)
set in the environment of this process; without them the page says the location is not configured.
Run it with the backend virtual environment's Python, e.g. a local double-click file containing
    "C:\\teps-local\\tmp\\venv-backend\\Scripts\\python.exe" -B tools\\start_docx_preview.py
usage: python tools/start_docx_preview.py [--no-browser | --practice | --provisional]

B25: the browser opens only after the page itself answers (HTTP 200), not just when the port is open. If port 8000 is
already held by a running TEPS practice server, that server's page is opened and no second server is started (its
settings are whatever it was started with); if another program holds the port, a short Korean message says so.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

HOST = "127.0.0.1"
PORT = 8000
URL = f"http://{HOST}:{PORT}/docx/preview"
PRACTICE_URL = f"http://{HOST}:{PORT}/practice"
PROVISIONAL_URL = f"http://{HOST}:{PORT}/practice?mode=provisional"
DEFAULTS = {
    "TEPS_DOCX_CONFIG": r"C:\teps-local\real-config\directive-config.candidate.json",
    "TEPS_DOCX_PROFILE": r"C:\teps-local\real-config\class-profile.candidate.json",
}
REPO = Path(__file__).resolve().parents[1]


def settings(env=None) -> dict[str, str]:
    env = os.environ if env is None else env
    return {k: env.get(k) or v for k, v in DEFAULTS.items()}


def port_in_use(host: str = HOST, port: int = PORT) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0


def dependencies_ok() -> bool:
    try:
        import fastapi, multipart, uvicorn  # noqa: F401,E401
    except ImportError:
        return False
    return True


def problems(s: dict[str, str]) -> list[str]:
    out = [f"{k}: file not found ({v})" for k, v in s.items() if not Path(v).is_file()]
    if not dependencies_ok():
        out.append("backend dependencies are not installed in this Python (fastapi, python-multipart, uvicorn)")
    if port_in_use():
        out.append(f"port {PORT} on {HOST} is already in use (is the server already running?)")
    return out


def page_ready(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=1) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001 - not up yet
        return False


def teps_server_running(host: str = HOST, port: int = PORT) -> bool:
    """True when the program on host:port answers like this app's backend (the practice records status API)."""
    try:
        with urllib.request.urlopen(f"http://{host}:{port}/api/practice/records/status", timeout=2) as r:
            body = json.loads(r.read().decode("utf-8"))
        return r.status == 200 and isinstance(body, dict) and body.get("api") == "teps-backend-practice/1" \
            and "configured" in body
    except Exception:  # noqa: BLE001 - anything else on the port
        return False


def _open_when_ready(url: str = URL, tries: int = 240, wait: float = 0.25) -> None:
    for _ in range(tries):
        if page_ready(url):
            webbrowser.open(url)
            return
        time.sleep(wait)
    print("화면이 준비되지 않아 브라우저를 열지 않았습니다. 이 창의 오류를 확인하세요.")


def already_running(target: str | None) -> int:
    """Port 8000 is taken: open the running TEPS server's page, or explain the conflict. Returns the exit code."""
    if teps_server_running():
        print("TEPS 연습 서버가 이미 실행 중입니다. 새로 시작하지 않고 그 서버의 화면을 엽니다.")
        print("  (설정을 바꿔 다시 시작하려면 먼저 기존 서버 창을 닫으세요.)")
        if target:
            webbrowser.open(target)
        return 0
    print(f"{PORT}번 포트를 다른 프로그램이 쓰고 있어 연습 서버를 시작할 수 없습니다.")
    print("  그 프로그램을 닫은 뒤 다시 실행하세요.")
    return 1


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else list(argv)
    if args not in ([], ["--no-browser"], ["--practice"], ["--provisional"]):
        print("usage: python tools/start_docx_preview.py [--no-browser | --practice | --provisional]", file=sys.stderr)
        return 2
    target = None if args == ["--no-browser"] else \
        {"--practice": PRACTICE_URL, "--provisional": PROVISIONAL_URL}.get(args[0] if args else "", URL)
    if port_in_use():
        return already_running(target)
    s = settings()
    found = problems(s)
    if found:
        print("Cannot start the DOCX preview server:")
        for p in found:
            print("  -", p)
        return 1
    os.environ.update(s)
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    sys.dont_write_bytecode = True
    os.chdir(REPO)
    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    print("TEPS DOCX preview server")
    print(f"  Screen: {URL}  (this computer only)")
    print(f"  Practice: {PRACTICE_URL}")
    print(f"  Practice, DOCX-mark provisional scoring: {PROVISIONAL_URL}")
    print("  Close this window or press Ctrl+C to stop the server.")
    print("  화면이 준비되면 브라우저가 열립니다. 이 창을 닫으면 서버가 멈춥니다.")
    if target:
        threading.Thread(target=_open_when_ready, args=(target,), daemon=True).start()
    import uvicorn
    uvicorn.run("backend.api:app", host=HOST, port=PORT, log_level="info")
    return 0


if __name__ == "__main__":
    sys.exit(main())
