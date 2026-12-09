from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..akash.clock import configured_block_time, fallback_block_time, measure_block_time
from ..akash.console import Console
from ..akash.transport import Response, Transport
from ..kernel.accounting import BlockTime, Rates
from ..kernel.budget import Clock, ExecutionBudget
from ..kernel.ids import InstallId
from ..kernel.outcome import AkashRejected
from ..kernel.settings import Settings
from ..remote.client import BoxClient
from ..store.db import ReadStore, WriteStore, in_write_tx

Say = Callable[[str], None]

CALIBRATE_S = 20.0


class NetworkInsideWriteTx(RuntimeError):
    pass


class GuardedTransport:
    def __init__(self, inner: Transport) -> None:
        self.inner = inner

    def send(
        self,
        method: str,
        url: str,
        *,
        timeout: float,
        headers: Mapping[str, str] | None = None,
        json_body: Any = None,
        data: bytes | None = None,
    ) -> Response:
        if in_write_tx():
            raise NetworkInsideWriteTx(
                f"{method} {url} was attempted inside a barge write transaction; finish the "
                "transaction first so other barge processes are never blocked on the network"
            )
        return self.inner.send(
            method, url, timeout=timeout, headers=headers, json_body=json_body, data=data
        )


@dataclass
class ReadEnv:
    settings: Settings
    installation: InstallId
    clock: Clock
    transport: Transport
    api_key: str
    agent_source: bytes
    say: Say
    version: str
    _block: BlockTime | None = field(default=None, repr=False)

    @property
    def root(self) -> Path:
        return self.settings.state_dir

    def reader(self) -> ReadStore:
        return ReadStore(self.root)

    def console(self) -> Console:
        if not self.api_key:
            raise AkashRejected(
                "no Akash Console API key; run `barge login` or set AKASH_API_KEY",
                ["barge login"],
            )
        return Console(GuardedTransport(self.transport), self.api_key)

    def box(self, url: str, token: str) -> BoxClient:
        return BoxClient(GuardedTransport(self.transport), url, token)

    def budget(self, seconds: float) -> ExecutionBudget:
        return ExecutionBudget(deadline=self.clock.now() + seconds, clock=self.clock)

    def block_time(self) -> BlockTime:
        if self._block is None:
            configured = configured_block_time(self.settings.block_seconds)
            measured = None
            if configured is None and self.api_key:
                measured = measure_block_time(self.console(), self.budget(CALIBRATE_S))
            self._block = configured or measured or fallback_block_time()
        return self._block

    def rates(self) -> Rates:
        return Rates(self.block_time(), self.settings.usd_per_act)


@dataclass
class WriteEnv(ReadEnv):
    def writer(self) -> WriteStore:
        return WriteStore(self.root)
