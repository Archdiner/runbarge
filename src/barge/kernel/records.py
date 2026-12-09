from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .accounting import AttemptCost, RunCost
from .ids import BoxName, Dseq, RunId
from .spec import BoxSpec
from .state import TERMINAL, BoxPhase, BoxState, ChainObs, JobPhase, ProviderObs


@dataclass(frozen=True)
class Owner:
    pid: int
    start: str
    host: str


@dataclass(frozen=True)
class CancelInfo:
    pid: int
    host: str
    at: float
    by: str

    def describe(self) -> str:
        return f"`barge {self.by}` from pid {self.pid} on {self.host}"

    def to_dict(self) -> dict[str, Any]:
        return {"pid": self.pid, "host": self.host, "at": self.at, "by": self.by}


@dataclass(frozen=True)
class AttemptRecord:
    run: RunId
    epoch: int
    state: BoxState
    created: float
    runtime_deadline: float
    dseq: Dseq | None = None
    provider: str = ""
    gpu: str = ""
    uact: float = 0.0
    leased_at: float | None = None
    ready_at: float | None = None
    closed_at: float | None = None
    url: str = ""
    token: str = ""
    boot_id: str = ""
    restarts: int = 0
    cause: str = ""
    reason: str = ""

    @property
    def phase(self) -> BoxPhase:
        return self.state.phase

    @property
    def terminal(self) -> bool:
        return self.state.phase in TERMINAL

    def cost(self) -> AttemptCost:
        return AttemptCost(
            epoch=self.epoch,
            phase=self.phase,
            uact_per_block=self.uact,
            leased_at=self.leased_at,
            closed_at=self.closed_at,
            runtime_deadline=self.runtime_deadline,
        )


@dataclass(frozen=True)
class RunRecord:
    run: RunId
    name: BoxName
    kind: str
    spec: BoxSpec
    created: float
    deadline: float
    owner: Owner
    attempts: tuple[AttemptRecord, ...] = ()
    cancel: CancelInfo | None = None
    ended: float | None = None
    note: str = ""

    @property
    def live(self) -> bool:
        return self.ended is None

    @property
    def current(self) -> AttemptRecord | None:
        return self.attempts[-1] if self.attempts else None

    @property
    def ready(self) -> AttemptRecord | None:
        cur = self.current
        if cur is not None and cur.phase is BoxPhase.READY:
            return cur
        return None

    @property
    def all_terminal(self) -> bool:
        return all(a.terminal for a in self.attempts)

    def cost(self) -> RunCost:
        return RunCost(
            attempts=tuple(a.cost() for a in self.attempts),
            budget_usd=self.spec.budget_usd,
            max_usd_hr=self.spec.max_usd_hr,
        )


@dataclass(frozen=True)
class JobRecord:
    run: RunId
    name: str
    cmd_sha256: str
    idempotency_key: str
    submitted: float
    phase: JobPhase
    exit_code: int | None = None


@dataclass(frozen=True)
class AttemptUpdate:
    dseq: Dseq | None = None
    provider: str | None = None
    gpu: str | None = None
    uact: float | None = None
    leased_at: float | None = None
    ready_at: float | None = None
    closed_at: float | None = None
    url: str | None = None
    token: str | None = None
    boot_id: str | None = None
    restarts: int | None = None
    cause: str | None = None
    reason: str | None = None

    def fields(self) -> dict[str, Any]:
        return {k: v for k, v in self.__dict__.items() if v is not None}


@dataclass(frozen=True)
class LedgerRow:
    run: RunId
    epoch: int
    data: dict[str, Any] = field(default_factory=dict)


INITIAL_STATE = BoxState(BoxPhase.INTENT, ChainObs.UNKNOWN, ProviderObs.UNSEEN, False)
