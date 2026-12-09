from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from typing import Any, Protocol

RUN_ID_ENV = "BARGE_RUN_ID"

DEFAULT_GPU_MODELS = ["a100", "h100", "rtx4090", "l40s", "a6000", "rtx3090"]
DEFAULT_IMAGE = "pytorch/pytorch:2.5.1-cuda12.4-cudnn9-runtime"


@dataclass(frozen=True)
class OwnedDeployment:
    backend: str
    run_id: str
    dseq: str
    provider: str


@dataclass
class BoxSpec:
    gpu_models: list[str] = field(default_factory=lambda: list(DEFAULT_GPU_MODELS))
    gpus: int = 1
    cpu: float = 8.0
    mem: str = "48Gi"
    disk: str = "60Gi"
    persist: str | None = None
    image: str = DEFAULT_IMAGE
    setup: str = ""
    hours: float = 3.0
    max_usd_hr: float = 1.0
    max_uact: int | None = None
    deny_providers: list[str] = field(default_factory=list)
    budget_usd: float | None = None
    retries: int = 2
    name: str = ""
    run_id: str = ""

    def validate(self) -> None:
        if self.hours <= 0:
            raise ValueError("hours must be > 0")
        if self.max_usd_hr <= 0:
            raise ValueError("max_usd_hr must be > 0")
        if self.gpus < 0:
            raise ValueError("gpus must be >= 0")
        if self.gpus and not self.gpu_models:
            raise ValueError("gpu_models is empty; use --gpu any to allow any card")
        if self.budget_usd is not None and self.budget_usd < self.worst_case_usd:
            raise ValueError(
                f"budget ${self.budget_usd:.2f} is below the worst case "
                f"${self.worst_case_usd:.2f} (max_usd_hr x hours). Raise "
                f"--budget to at least ${self.worst_case_usd:.2f}, or lower "
                "--hours or --max-usd-hr"
            )

    @property
    def worst_case_usd(self) -> float:
        return round(self.max_usd_hr * self.hours, 4)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BoxSpec:
        fields = set(cls.__dataclass_fields__)
        return cls(**{k: v for k, v in data.items() if k in fields})


@dataclass
class Offer:
    provider: str
    gpu_model: str
    usd_hr: float
    raw: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "gpu_model": self.gpu_model,
            "usd_hr": round(self.usd_hr, 4),
        }


@dataclass
class Handle:
    name: str
    backend: str
    dseq: str
    provider: str
    url: str
    token: str
    usd_hr: float
    created: float
    hours: float
    gpu: str
    persist: str | None = None
    boot_id: str | None = None
    ready_after_s: float = 0.0
    run_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Handle:
        fields = set(cls.__dataclass_fields__)
        return cls(**{k: v for k, v in data.items() if k in fields})


@dataclass
class BoxStatus:
    state: str
    url: str
    usd_hr: float
    spent_usd: float
    age_h: float
    restarts: int
    boot_id: str | None = None
    escrow_transferred_act: float | None = None
    extra: dict[str, Any] = field(default_factory=dict)


class Phase(StrEnum):
    CREATING = "creating"
    BIDDING = "bidding"
    LEASED = "leased"
    BOOTING = "booting"
    OPEN = "open"


@dataclass(frozen=True)
class Progress:
    phase: Phase
    dseq: str = ""
    provider: str = ""
    gpu: str = ""
    usd_hr: float = 0.0
    uact: float = 0.0
    note: str = ""


@dataclass(frozen=True)
class AttemptFailed:
    dseq: str
    provider: str
    gpu: str
    usd_hr: float
    uact: float
    leased_at: float
    closed_at: float
    reason: str
    cause: str = "provider"


Event = Progress | AttemptFailed
OnEvent = Callable[[Event], None]
ShouldStop = Callable[[], bool]


class Backend(Protocol):
    name: str

    def quote(self, spec: BoxSpec) -> list[Offer]: ...

    def create(
        self,
        spec: BoxSpec,
        offer: Offer | None = None,
        on_event: OnEvent | None = None,
        should_stop: ShouldStop | None = None,
    ) -> Handle: ...

    def status(self, h: Handle) -> BoxStatus: ...

    def close(self, owned: OwnedDeployment) -> None: ...

    def deployment_state(self, dseq: str) -> str: ...

    def funding(self) -> str | None: ...

    def list_active(self) -> list[Handle]: ...

    def reconcile(
        self,
        installation_id: str,
        owned_run_ids: set[str],
        orphans: set[str],
        apply: bool = True,
    ) -> dict[str, list[str]]: ...
