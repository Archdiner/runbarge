from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, replace
from typing import Any

from .outcome import InvalidInput

DEFAULT_GPU_MODELS: tuple[str, ...] = ("a100", "h100", "rtx4090", "l40s", "a6000", "rtx3090")
DEFAULT_IMAGE = "pytorch/pytorch:2.5.1-cuda12.4-cudnn9-runtime"
ANY_GPU = "any"

_IMAGE = re.compile(r"[a-z0-9][a-z0-9._/:@+-]{0,254}")
_SIZE = re.compile(r"[0-9]+(\.[0-9]+)?(Mi|Gi|Ti)")
_MODEL = re.compile(r"[a-z0-9][a-z0-9-]{0,40}(?::[0-9]+(?:gi|mi|ti)?)?")
_PROVIDER = re.compile(r"akash1[0-9a-z]{38,58}|[A-Za-z0-9._-]{1,80}")


def _size(raw: str, what: str) -> str:
    if not _SIZE.fullmatch(raw):
        raise InvalidInput(f"{what} {raw!r} must look like 48Gi, 512Mi or 1Ti")
    return raw


def parse_models(raw: str | list[str] | tuple[str, ...] | None) -> tuple[str, ...]:
    if raw is None:
        return DEFAULT_GPU_MODELS
    items = raw.split(",") if isinstance(raw, str) else list(raw)
    models = tuple(item.strip().lower() for item in items if item.strip())
    if models == (ANY_GPU,):
        return models
    for model in models:
        if not _MODEL.fullmatch(model):
            raise InvalidInput(
                f"GPU model {model!r} must be a lowercase model name such as a100 or h100"
            )
    return models


def parse_list(raw: str | list[str] | tuple[str, ...] | None) -> tuple[str, ...]:
    if raw is None:
        return ()
    items = raw.split(",") if isinstance(raw, str) else list(raw)
    out = tuple(item.strip() for item in items if item.strip())
    for item in out:
        if not _PROVIDER.fullmatch(item):
            raise InvalidInput(f"provider {item!r} is not a provider address")
    return out


@dataclass(frozen=True)
class BoxSpec:
    gpu_models: tuple[str, ...] = DEFAULT_GPU_MODELS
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
    deny_providers: tuple[str, ...] = field(default_factory=tuple)
    budget_usd: float | None = None
    retries: int = 2

    def __post_init__(self) -> None:
        if self.hours <= 0:
            raise InvalidInput("--hours must be above 0")
        if self.max_usd_hr <= 0:
            raise InvalidInput("--max-usd-hr must be above 0")
        if self.gpus < 0:
            raise InvalidInput("--gpus must be 0 or more")
        if self.cpu <= 0:
            raise InvalidInput("--cpu must be above 0")
        if self.retries < 0:
            raise InvalidInput("--retries must be 0 or more")
        if self.gpus and not self.gpu_models:
            raise InvalidInput("no GPU model given; pass --gpu any to allow any card")
        if self.budget_usd is not None and self.budget_usd <= 0:
            raise InvalidInput("--budget must be above 0")
        if self.max_uact is not None and self.max_uact <= 0:
            raise InvalidInput("--max-uact must be above 0")
        if not _IMAGE.fullmatch(self.image):
            raise InvalidInput(f"image {self.image!r} is not a container image reference")
        _size(self.mem, "--mem")
        _size(self.disk, "--disk")
        if self.persist is not None:
            _size(self.persist, "--persist")

    @property
    def cpu_only(self) -> bool:
        return self.gpus == 0

    @property
    def gpu_label(self) -> str:
        return "cpu" if self.cpu_only else self.gpu_models[0]

    @property
    def ceiling_usd(self) -> float:
        if self.budget_usd is None:
            return self.max_usd_hr * self.hours
        return min(self.budget_usd, self.max_usd_hr * self.hours)

    def with_models(self, models: tuple[str, ...]) -> BoxSpec:
        return replace(self, gpu_models=parse_models(list(models)))

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["gpu_models"] = list(self.gpu_models)
        data["deny_providers"] = list(self.deny_providers)
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BoxSpec:
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        if "gpu_models" in known:
            known["gpu_models"] = parse_models(known["gpu_models"])
        if "deny_providers" in known:
            known["deny_providers"] = parse_list(known["deny_providers"])
        return cls(**known)
