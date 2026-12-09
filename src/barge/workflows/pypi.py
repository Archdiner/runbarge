from __future__ import annotations

from typing import Any

from ..akash.ops import DefinitiveError, TransientError
from ..akash.transport import Transport

PYPI = "https://pypi.org/pypi/runbarge/json"
CONSOLE_PING = "https://console-api.akash.network/v1/deployments"


def fetch_latest(transport: Transport, timeout: float) -> str | None:
    try:
        resp = transport.send("GET", PYPI, timeout=timeout)
    except (TransientError, DefinitiveError):
        return None
    data: Any = resp.json()
    if resp.status != 200 or not isinstance(data, dict):
        return None
    info = data.get("info")
    return str(info.get("version")) if isinstance(info, dict) and info.get("version") else None


def network_ok(transport: Transport, timeout: float = 10.0) -> bool:
    try:
        transport.send("GET", CONSOLE_PING, timeout=timeout)
    except (TransientError, DefinitiveError):
        return False
    return True
