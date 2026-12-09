from __future__ import annotations

import json
import os
import secrets
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_CONFIG = Path.home() / ".config" / "barge" / "config.toml"
DEFAULT_STATE = Path.home() / ".local" / "share" / "barge"


@dataclass
class Config:
    api_key: str = ""
    budget_usd_per_day: float | None = None
    start_timeout_min: float = 10.0
    gpu_start_timeout_min: float = 20.0
    bid_wait_s: float = 90.0
    agent_grace_s: float = 180.0
    start_timeout_set: bool = False
    chunk_bytes: int = 1_000_000
    download_chunk_bytes: int = 8_000_000
    block_seconds: float = 5.83
    usd_per_act: float = 1.0
    deny_providers: list[str] = field(default_factory=list)
    require_pilot: bool = False
    orphan_grace_s: float = 600.0
    state_dir: Path = DEFAULT_STATE
    installation_id: str = ""

    @property
    def boxes_dir(self) -> Path:
        return self.state_dir / "boxes"

    @property
    def intents_dir(self) -> Path:
        return self.state_dir / "intents"

    @property
    def locks_dir(self) -> Path:
        return self.state_dir / "locks"

    @property
    def installation_path(self) -> Path:
        return self.state_dir / "installation.json"

    @property
    def ledger_path(self) -> Path:
        return self.state_dir / "ledger.jsonl"

    def ensure(self) -> None:
        self.boxes_dir.mkdir(parents=True, exist_ok=True)
        self.intents_dir.mkdir(parents=True, exist_ok=True)
        self.locks_dir.mkdir(parents=True, exist_ok=True)
        self.installation_id = self._ensure_installation()

    def _ensure_installation(self) -> str:
        if self.installation_path.exists():
            try:
                return str(json.loads(self.installation_path.read_text())["id"])
            except Exception:
                pass
        install_id = secrets.token_hex(8)
        fd = os.open(
            self.installation_path,
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
            0o600,
        )
        with os.fdopen(fd, "w") as fh:
            json.dump({"id": install_id}, fh)
        return install_id

    def timeout_min(self, gpus: int) -> float:
        return self.gpu_start_timeout_min if gpus else self.start_timeout_min


def _num(name: str, default):
    raw = os.environ.get(name)
    if raw in (None, ""):
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _keyring_key() -> str:
    try:
        import keyring

        return keyring.get_password("barge", "akash") or ""
    except Exception:
        return ""


def load_config(path: Path | None = None) -> Config:
    path = path or DEFAULT_CONFIG
    data: dict = {}
    if path.exists():
        with path.open("rb") as fh:
            data = tomllib.load(fh)

    state = Path(
        os.environ.get("BARGE_STATE_DIR", data.get("state_dir", DEFAULT_STATE))
    ).expanduser()

    cfg = Config(
        api_key=os.environ.get("AKASH_API_KEY", "")
        or str(data.get("api_key", ""))
        or _keyring_key(),
        budget_usd_per_day=_num("BARGE_BUDGET_USD_PER_DAY", data.get("budget_usd_per_day")),
        start_timeout_min=_num("BARGE_START_TIMEOUT_MIN", data.get("start_timeout_min", 10)),
        gpu_start_timeout_min=_num(
            "BARGE_GPU_START_TIMEOUT_MIN", data.get("gpu_start_timeout_min", 20)
        ),
        bid_wait_s=_num("BARGE_BID_WAIT_S", data.get("bid_wait_s", 90)),
        agent_grace_s=_num("BARGE_AGENT_GRACE_S", data.get("agent_grace_s", 180)),
        chunk_bytes=int(_num("BARGE_CHUNK_BYTES", data.get("chunk_bytes", 1_000_000))),
        download_chunk_bytes=int(
            _num("BARGE_DOWNLOAD_CHUNK_BYTES", data.get("download_chunk_bytes", 8_000_000))
        ),
        block_seconds=_num("AKASH_BLOCK_SECONDS", data.get("block_seconds", 5.83)),
        usd_per_act=_num("AKASH_USD_PER_ACT", data.get("usd_per_act", 1.0)),
        deny_providers=[x.strip() for x in str(data.get("deny", "")).split(",") if x.strip()],
        require_pilot=bool(data.get("require_pilot", False)),
        orphan_grace_s=_num("BARGE_ORPHAN_GRACE_S", data.get("orphan_grace_s", 600)),
        state_dir=state,
    )
    cfg.ensure()
    return cfg
