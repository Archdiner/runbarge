"""Per-box state files, mode 600, atomic writes.

State lives in ~/.local/share/skygpu/boxes/NAME.json. It holds the dseq,
ingress URL, box token, price, and the boot id last seen. Keep it out of git.
"""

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
