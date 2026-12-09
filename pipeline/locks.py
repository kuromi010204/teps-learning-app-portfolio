"""Owner-identified lock files for the ingestion pipeline (D1, D3).

A lock is a file created with O_CREAT|O_EXCL that records who holds it:
    {"token", "purpose", "pid", "host", "process_start", "boot_id", "created_at", "state"}

Recovery of an existing lock (only when the caller passes recover_stale=True):
  * same host AND state == "aborted"                      -> recoverable (owner gave up itself)
  * same host AND owner PID not running                    -> recoverable
  * same host AND PID running but its start time differs   -> recoverable (PID was reused)
  * same host AND PID running with the recorded start time -> REFUSED (owner alive)
  * different host, unreadable lock, or owner state that cannot be determined
                                                           -> REFUSED: manual recovery required
Releasing only deletes the file if it still carries this holder's token.

Windows: a file that another process has open (e.g. a waiter reading the owner record) cannot be
deleted (WinError 32), and creating a file whose deletion is still pending fails with "access
denied". Both are transient: unlink is retried (UNLINK_ATTEMPTS), and a PermissionError from the
exclusive create is treated as "busy, try again" for a short grace period even with wait_s=0.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path


UNLINK_ATTEMPTS = 40          # ~4 s worst case
CREATE_GRACE_S = 2.0          # transient PermissionError on create (Windows delete-pending)


def _unlink_retry(path: Path) -> None:
    """Delete path; retry while another process briefly has it open (Windows sharing violation)."""
    for i in range(UNLINK_ATTEMPTS):
        try:
            path.unlink()
            return
        except FileNotFoundError:
            return
        except PermissionError:
            if i == UNLINK_ATTEMPTS - 1:
                raise
            time.sleep(min(0.2, 0.01 * 2 ** i))


class LockedError(RuntimeError):
    """The lock is held (or cannot be safely recovered). The message says what to do."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _boot_id() -> str | None:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except OSError:
        return None


def process_info(pid: int) -> tuple[bool | None, str | None]:
    """(running?, start-time token) for a PID on THIS host. None = cannot be determined."""
    if sys.platform == "win32":
        return _win_process_info(pid)
    stat = Path(f"/proc/{pid}/stat")
    if Path("/proc/self/stat").exists():                  # Linux
        try:
            raw = stat.read_text(encoding="ascii", errors="replace")
        except FileNotFoundError:
            return False, None
        except OSError:
            return None, None
        fields = raw[raw.rfind(")") + 2:].split()
        if len(fields) < 20:
            return None, None
        if fields[0] == "Z":                               # zombie: exited
            return False, None
        return True, f"{_boot_id()}:{fields[19]}"          # field 22 = starttime (clock ticks since boot)
    try:                                                   # other POSIX: liveness only
        os.kill(pid, 0)
        return True, None
    except ProcessLookupError:
        return False, None
    except PermissionError:
        return True, None
    except OSError:
        return None, None


def _win_process_info(pid: int) -> tuple[bool | None, str | None]:
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    PROCESS_QUERY_LIMITED_INFORMATION, STILL_ACTIVE, ERROR_INVALID_PARAMETER = 0x1000, 259, 87
    h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return (False, None) if ctypes.get_last_error() == ERROR_INVALID_PARAMETER else (None, None)
    try:
        code = wintypes.DWORD()
        if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
            return None, None
        if code.value != STILL_ACTIVE:
            return False, None
        times = [wintypes.FILETIME() for _ in range(4)]
        if not k32.GetProcessTimes(h, *[ctypes.byref(t) for t in times]):
            return True, None
        c = times[0]
        return True, str((c.dwHighDateTime << 32) | c.dwLowDateTime)  # creation time, 100 ns since 1601
    finally:
        k32.CloseHandle(h)


def assess_lock(info: dict | None) -> tuple[bool, str]:
    """(recoverable?, reason) for an existing lock record."""
    if not isinstance(info, dict) or not isinstance(info.get("pid"), int):
        return False, "lock file is unreadable or has no owner record"
    host, pid = info.get("host"), info["pid"]
    if host != socket.gethostname():
        return False, f"lock belongs to another host ({host!r}); its owner cannot be checked from here"
    if info.get("state") == "aborted":
        return True, f"owner pid {pid} marked the lock as aborted"
    running, start = process_info(pid)
    if running is None:
        return False, f"cannot determine whether owner pid {pid} is running"
    if not running:
        return True, f"owner pid {pid} is no longer running"
    if start is None or info.get("process_start") is None:
        return False, f"pid {pid} is running and its start time cannot be compared"
    if start != info["process_start"]:
        return True, f"pid {pid} was reused by another process (start time differs)"
    return False, f"owner pid {pid} is still running"


class ProcessLock:
    def __init__(self, path: Path, purpose: str):
        self.path = Path(path)
        self.purpose = purpose
        self.token: str | None = None

    def read(self) -> dict | None:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return None

    def _record(self) -> dict:
        running, start = process_info(os.getpid())
        return {"token": uuid.uuid4().hex, "purpose": self.purpose, "pid": os.getpid(),
                "host": socket.gethostname(), "process_start": start, "boot_id": _boot_id(),
                "created_at": _now(), "state": "held"}

    def acquire(self, *, wait_s: float = 0.0, recover_stale: bool = False, poll_s: float = 0.1) -> "ProcessLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + max(0.0, wait_s)
        grace = time.monotonic() + max(wait_s, CREATE_GRACE_S)
        while True:
            rec = self._record()
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except PermissionError:
                # Windows: the previous lock file is being deleted (or briefly open). Not a holder.
                if time.monotonic() < grace:
                    time.sleep(0.02)
                    continue
                raise
            except FileExistsError:
                info = self.read()
                if recover_stale:
                    ok, why = assess_lock(info)
                    if ok:
                        self._remove_if(info)
                        continue
                if time.monotonic() < deadline:
                    time.sleep(poll_s)
                    continue
                raise LockedError(self._busy_message(info, recover_stale))
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(rec, f)
                f.flush()
                os.fsync(f.fileno())
            self.token = rec["token"]
            return self

    def _remove_if(self, info: dict | None) -> None:
        """Remove the lock only if it still holds the record we assessed (no race with a new owner)."""
        current = self.read()
        if current == info or (info is None and current is None):
            _unlink_retry(self.path)

    def _busy_message(self, info: dict | None, tried_recover: bool) -> str:
        ok, why = assess_lock(info)
        owner = (f"pid {info.get('pid')} on {info.get('host')!r}, purpose {info.get('purpose')!r}, "
                 f"state {info.get('state')!r}, since {info.get('created_at')}") if isinstance(info, dict) else "unknown owner"
        if ok and not tried_recover:
            todo = "the owner is gone: rerun with recover_stale_lock=True"
        elif ok:
            todo = "recovery raced with another process: retry"
        elif "still running" in why:
            todo = "wait for it to finish and retry, or pass lock_wait_s=<seconds> to wait automatically"
        else:
            todo = (f"manual recovery required: make sure no pipeline is running on any machine using this "
                    f"data directory, then delete {self.path} and retry")
        return f"{self.path} is held ({owner}): {why}. Next step: {todo}."

    def mark_aborted(self, error: str) -> None:
        """Keep the lock but record that its owner gave up, so a later run may recover it."""
        info = self.read()
        if not isinstance(info, dict) or info.get("token") != self.token:
            return
        info.update(state="aborted", aborted_at=_now(), error=error[:500])
        body = json.dumps(info)
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            tmp.write_text(body, encoding="utf-8")
            for i in range(5):
                try:
                    os.replace(tmp, self.path)
                    return
                except PermissionError:
                    time.sleep(min(0.5, 0.05 * 2 ** i))
        except OSError:
            pass
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass
        # Rename keeps failing (e.g. Windows sharing violation): overwrite in place. A torn write
        # leaves an unreadable lock, which assess_lock treats as "manual recovery" - still safe.
        try:
            with open(self.path, "w", encoding="utf-8") as f:
                f.write(body)
                f.flush()
                os.fsync(f.fileno())
        except OSError:
            pass

    def release(self) -> None:
        info = self.read()
        if isinstance(info, dict) and info.get("token") == self.token:
            _unlink_retry(self.path)      # on final failure the lock stays (fail-closed) and the
        self.token = None                 # error propagates; the dead owner is then recoverable

    def __enter__(self) -> "ProcessLock":
        return self

    def __exit__(self, *exc) -> None:
        self.release()
