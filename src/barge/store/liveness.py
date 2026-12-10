from __future__ import annotations

import os
import socket
import subprocess
from pathlib import Path

from ..kernel.ids import RunId
from ..kernel.outcome import InvalidInput
from ..kernel.records import Owner

try:
    import fcntl
except ImportError:
    raise InvalidInput(
        "barge requires macOS, Linux, or WSL "
        "(POSIX file locking is not available on native Windows)"
    ) from None

LOCKS = "locks"


def proc_start(pid: int) -> str:
    try:
        return subprocess.check_output(
            ["ps", "-o", "lstart=", "-p", str(pid)], text=True, timeout=5
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return ""


_SELF_OWNER: Owner | None = None


def this_owner() -> Owner:
    global _SELF_OWNER
    pid = os.getpid()
    if _SELF_OWNER is None or _SELF_OWNER.pid != pid:
        _SELF_OWNER = Owner(pid, proc_start(pid), socket.gethostname())
    return _SELF_OWNER


def pid_alive(owner: Owner) -> bool:
    if owner.host and owner.host != socket.gethostname():
        return True
    try:
        os.kill(owner.pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return not owner.start or proc_start(owner.pid) == owner.start


def _lock_path(root: Path, run: RunId) -> Path:
    folder = root / LOCKS
    folder.mkdir(parents=True, exist_ok=True)
    return folder / (run.replace(":", "-") + ".lock")


class RunLease:
    def __init__(self, fd: int) -> None:
        self._fd: int | None = fd

    def release(self) -> None:
        if self._fd is None:
            return
        try:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
        finally:
            os.close(self._fd)
            self._fd = None


def hold(root: Path, run: RunId) -> RunLease | None:
    fd = os.open(_lock_path(root, run), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return RunLease(fd)


def owner_running(root: Path, run: RunId) -> bool:
    lease = hold(root, run)
    if lease is None:
        return True
    lease.release()
    return bool(":" in run and _lock_held(root / LOCKS / f"{run}.lock"))


def _lock_held(path: Path) -> bool:
    try:
        fd = os.open(path, os.O_RDWR)
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)
