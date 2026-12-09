from __future__ import annotations

import fcntl
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from ..config import Config


class State:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.cfg.ensure()

    def path(self, name: str) -> Path:
        if not name or "/" in name or ".." in name:
            raise ValueError("bad box name")
        return self.cfg.boxes_dir / f"{name}.json"

    def save(self, name: str, data: dict[str, Any]) -> None:
        path = self.path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w") as fh:
                json.dump(data, fh, indent=1, sort_keys=True)
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)

    def load(self, name: str) -> dict[str, Any]:
        path = self.path(name)
        if not path.exists():
            raise KeyError(f"no box named {name}")
        with path.open() as fh:
            return json.load(fh)

    def exists(self, name: str) -> bool:
        return self.path(name).exists()

    def all(self) -> list[dict[str, Any]]:
        out = []
        for path in sorted(self.cfg.boxes_dir.glob("*.json")):
            try:
                with path.open() as fh:
                    data = json.load(fh)
                data.setdefault("name", path.stem)
                out.append(data)
            except Exception:
                continue
        return out

    def name_lock_path(self, name: str) -> Path:
        self.path(name)
        return self.cfg.boxes_dir / f"{name}.lock"

    def acquire_name_lock(self, name: str) -> int | None:
        path = self.name_lock_path(name)
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return None
        return fd

    def update(self, box_name: str, clear: tuple[str, ...] = (), **patch: Any) -> dict[str, Any]:
        name = box_name
        patch.pop("name", None)
        path = self.path(name)
        fd = os.open(self.name_lock_path(name), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            data = self.load(name) if path.exists() else {"name": name}
            for key in clear:
                data.pop(key, None)
            old_closed = data.get("closed")
            old_cancel = data.get("cancel")
            data.update(patch)
            if old_closed:
                data["closed"] = min(old_closed, patch.get("closed") or old_closed)
            if old_cancel and not patch.get("cancel"):
                data["cancel"] = old_cancel
            self.save(name, data)
            return data
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def close(self, name: str, **patch: Any) -> None:
        patch.setdefault("closed", time.time())
        self.update(name, **patch)

    def intent_path(self, run_id: str) -> Path:
        if not run_id or "/" in run_id or ".." in run_id:
            raise ValueError("bad run id")
        return self.cfg.intents_dir / f"{run_id}.json"

    def write_intent(self, run_id: str, data: dict[str, Any]) -> None:
        path = self.intent_path(run_id)
        tmp = path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh, indent=1, sort_keys=True)
        os.replace(tmp, path)

    def update_intent(self, run_id: str, **patch: Any) -> None:
        path = self.intent_path(run_id)
        data = json.loads(path.read_text()) if path.exists() else {"run_id": run_id}
        data.update(patch)
        self.write_intent(run_id, data)

    def close_intent(self, run_id: str, reason: str = "") -> None:
        self.update_intent(run_id, closed=time.time(), reason=reason)

    def intents(self) -> list[dict[str, Any]]:
        out = []
        for path in sorted(self.cfg.intents_dir.glob("*.json")):
            try:
                out.append(json.loads(path.read_text()))
            except Exception:
                continue
        return out

    def lock_path(self, run_id: str) -> Path:
        if not run_id or "/" in run_id or ".." in run_id:
            raise ValueError("bad run id")
        return self.cfg.locks_dir / f"{run_id}.lock"

    def acquire_lock(self, run_id: str) -> int | None:
        path = self.lock_path(run_id)
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return None
        return fd

    @staticmethod
    def release_lock(fd: int | None) -> None:
        if fd is None:
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def lock_held(self, run_id: str) -> bool:
        fd = self.acquire_lock(run_id)
        if fd is None:
            return True
        self.release_lock(fd)
        return False

    @staticmethod
    def pid_alive(pid: int | None, start: str = "") -> bool:
        if not pid:
            return False
        try:
            os.kill(int(pid), 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            pass
        if start:
            return State.proc_start(int(pid)) == start
        return True

    @staticmethod
    def proc_start(pid: int) -> str:
        try:
            return subprocess.check_output(
                ["ps", "-o", "lstart=", "-p", str(pid)], text=True, timeout=5
            ).strip()
        except Exception:
            return ""
