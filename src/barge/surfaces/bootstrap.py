from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from pathlib import Path

from .. import __version__
from ..akash.clock import SystemClock
from ..akash.transport import RequestsTransport, Transport
from ..kernel.budget import Clock
from ..kernel.settings import Settings
from ..store import config as store_config
from ..store.open import open_store
from ..workflows.env import WriteEnv

AGENT = Path(__file__).resolve().parents[1] / "remote" / "agent.py"


def agent_source() -> bytes:
    return AGENT.read_bytes()


def make_env(
    say: Callable[[str], None],
    *,
    settings: Settings | None = None,
    env_vars: Mapping[str, str] | None = None,
    transport: Transport | None = None,
    clock: Clock | None = None,
    api_key: str | None = None,
) -> tuple[WriteEnv, str]:
    env_vars = env_vars if env_vars is not None else os.environ
    settings = settings or store_config.load_settings(env=env_vars)
    opened = open_store(settings.state_dir)
    if opened.imported:
        say(f"imported barge 0.1 state: {opened.imported}")
    if api_key is None:
        key, source = store_config.api_key(env_vars)
    else:
        key, source = api_key, "explicit"
    env = WriteEnv(
        settings=settings,
        installation=opened.installation,
        clock=clock or SystemClock(),
        transport=transport or RequestsTransport(),
        api_key=key,
        agent_source=agent_source(),
        say=say,
        version=__version__,
    )
    return env, source
