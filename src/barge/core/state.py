from __future__ import annotations

import json
import os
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
        tmp = path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh, indent=1, sort_keys=True)
        os.replace(tmp, path)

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

    def close(self, name: str, **patch: Any) -> None:
        data = self.load(name)
        data.update(patch)
        data.setdefault("closed", time.time())
        self.save(name, data)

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
