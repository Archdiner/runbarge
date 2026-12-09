from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from .outcome import InvalidInput


@dataclass(frozen=True)
class Settings:
    state_dir: Path
    budget_usd_per_day: float | None = None
    start_timeout_min: float = 10.0
    gpu_start_timeout_min: float = 20.0
    start_timeout_set: bool = False
    bid_wait_s: float = 90.0
    agent_grace_s: float = 180.0
    block_seconds: float | None = None
    usd_per_act: float = 1.0
    deny_providers: tuple[str, ...] = ()
    require_pilot: bool = False
    orphan_grace_s: float = 600.0
    close_verify_s: float = 90.0
    poll_s: float = 10.0
    bid_poll_s: float = 8.0

    def start_timeout(self, gpus: int) -> float:
        return self.gpu_start_timeout_min if gpus else self.start_timeout_min

    def with_start_timeout(self, minutes: float) -> Settings:
        if minutes <= 0:
            return self
        return replace(
            self,
            start_timeout_min=minutes,
            gpu_start_timeout_min=minutes,
            start_timeout_set=True,
        )


ENV_NUMBERS: Mapping[str, str] = {
    "BARGE_BUDGET_USD_PER_DAY": "budget_usd_per_day",
    "BARGE_START_TIMEOUT_MIN": "start_timeout_min",
    "BARGE_GPU_START_TIMEOUT_MIN": "gpu_start_timeout_min",
    "BARGE_BID_WAIT_S": "bid_wait_s",
    "BARGE_AGENT_GRACE_S": "agent_grace_s",
    "AKASH_BLOCK_SECONDS": "block_seconds",
    "AKASH_USD_PER_ACT": "usd_per_act",
    "BARGE_ORPHAN_GRACE_S": "orphan_grace_s",
    "BARGE_CLOSE_VERIFY_S": "close_verify_s",
    "BARGE_POLL_S": "poll_s",
    "BARGE_BID_POLL_S": "bid_poll_s",
}

FILE_NUMBERS = tuple(ENV_NUMBERS.values())
CONFIG_FILE_KEYS: frozenset[str] = frozenset(
    (*FILE_NUMBERS, "api_key", "state_dir", "deny", "require_pilot")
)
EXPERIMENTAL_ENV = "BARGE_EXPERIMENTAL"


def experimental_enabled(env: Mapping[str, str] | None = None, *, flag: bool = False) -> bool:
    """Return True only when experimental features are explicitly opted into."""
    if flag:
        return True
    if env is None:
        return False
    return (env.get(EXPERIMENTAL_ENV) or "").strip().lower() in ("1", "true", "yes", "on")


def _number(raw: Any, name: str) -> float:
    try:
        return float(raw)
    except (TypeError, ValueError):
        raise InvalidInput(f"{name} must be a number, got {raw!r}") from None


def parse_settings(
    file_data: Mapping[str, Any], env: Mapping[str, str], default_state: Path
) -> Settings:
    values: dict[str, Any] = {}
    for key in FILE_NUMBERS:
        if file_data.get(key) is not None:
            values[key] = _number(file_data[key], key)
    for env_key, key in ENV_NUMBERS.items():
        if env.get(env_key):
            values[key] = _number(env[env_key], env_key)
    deny = str(file_data.get("deny", "")) + "," + env.get("AKASH_DENY", "")
    state = env.get("BARGE_STATE_DIR") or file_data.get("state_dir") or default_state
    return Settings(
        state_dir=Path(str(state)).expanduser(),
        deny_providers=tuple(x.strip() for x in deny.split(",") if x.strip()),
        require_pilot=bool(file_data.get("require_pilot", False)),
        **values,
    )
