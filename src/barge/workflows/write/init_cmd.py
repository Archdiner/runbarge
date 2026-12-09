from __future__ import annotations

import json
import tomllib
from pathlib import Path

from ...kernel.outcome import InvalidInput, Outcome, ok
from ...kernel.settings import parse_settings
from ...kernel.spec import parse_list
from ...store.config import DEFAULT_STATE
from ...store.files import atomic_write


def render_config_toml(
    *,
    budget_usd_per_day: float | None = 10.0,
    require_pilot: bool = False,
    deny: tuple[str, ...] = (),
    state_dir: str = "",
) -> str:
    """Render a barge config.toml document from validated settings."""
    lines = ["# barge configuration", ""]
    if budget_usd_per_day is not None:
        if budget_usd_per_day <= 0:
            raise InvalidInput("budget_usd_per_day must be above 0")
        lines.append(f"budget_usd_per_day = {float(budget_usd_per_day)}")
    else:
        lines.append("# budget_usd_per_day = 10.0")
    lines.append(f"require_pilot = {'true' if require_pilot else 'false'}")
    cleaned_deny = parse_list(list(deny))
    lines.append(f"deny = {json.dumps(','.join(cleaned_deny))}")
    cleaned_state = state_dir.strip()
    if cleaned_state:
        lines.append(f"state_dir = {json.dumps(cleaned_state)}")
    lines.append("")
    return "\n".join(lines)


def init_config(
    config_path: Path,
    *,
    budget_usd_per_day: float | None = 10.0,
    require_pilot: bool = False,
    deny: tuple[str, ...] = (),
    force: bool = False,
) -> Outcome:
    """Write a validated config.toml atomically at 0o600, refusing overwrite unless forced."""
    if config_path.is_dir():
        raise InvalidInput(f"{config_path} is a directory; pass a config file path")
    if config_path.exists() and not force:
        raise InvalidInput(f"{config_path} already exists; pass force=True to overwrite")

    text = render_config_toml(
        budget_usd_per_day=budget_usd_per_day,
        require_pilot=require_pilot,
        deny=deny,
    )
    parsed = tomllib.loads(text)
    settings = parse_settings(parsed, {}, DEFAULT_STATE)
    try:
        atomic_write(config_path, text.encode("utf-8"), mode=0o600)
    except OSError as exc:
        raise InvalidInput(f"cannot write config file {config_path}: {exc}") from None
    return ok(
        {
            "path": str(config_path),
            "budget_usd_per_day": settings.budget_usd_per_day,
            "require_pilot": settings.require_pilot,
            "deny": list(settings.deny_providers),
        },
        f"wrote {config_path}",
    )
