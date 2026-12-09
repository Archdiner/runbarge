from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any

from .decisions import Offer
from .spec import BoxSpec


@dataclass(frozen=True)
class Variant:
    ram_gi: float
    free: int
    total: int
    min_usd_hr: float


@dataclass(frozen=True)
class MarketModel:
    model: str
    variants: tuple[Variant, ...]

    @property
    def free(self) -> int:
        return sum(v.free for v in self.variants)

    @property
    def ram_gi(self) -> float:
        return max((v.ram_gi for v in self.variants), default=0.0)

    def cheapest(self, ram_gi: float = 0.0) -> Variant | None:
        fits = [v for v in self.variants if v.free and v.ram_gi >= ram_gi]
        return min(fits, key=lambda v: v.min_usd_hr, default=None)


@dataclass(frozen=True)
class Diagnosis:
    reasons: list[str]
    next_steps: list[str] = field(default_factory=list)

    def message(self) -> str:
        lines = ["no acceptable offer."] + [f"  - {r}" for r in self.reasons]
        if self.next_steps:
            lines.append("next:")
            lines += [f"  {step}" for step in self.next_steps]
        return "\n".join(lines)


def market_from_prices(payload: dict[str, Any]) -> dict[str, MarketModel]:
    variants: dict[str, list[Variant]] = {}
    for item in payload.get("models") or []:
        if str(item.get("vendor") or "nvidia") != "nvidia":
            continue
        avail = item.get("availability") or {}
        price = (item.get("price") or {}).get("min")
        variants.setdefault(str(item.get("model") or ""), []).append(
            Variant(
                ram_gi=_gi(str(item.get("ram") or "")),
                free=int(avail.get("available") or 0),
                total=int(avail.get("total") or 0),
                min_usd_hr=float(price) if price is not None else math.inf,
            )
        )
    return {model: MarketModel(model, tuple(found)) for model, found in variants.items()}


def _gi(size: str) -> float:
    match = re.match(r"([\d.]+)\s*([GMT]i?)?", size or "")
    if not match:
        return 0.0
    value = float(match.group(1))
    unit = (match.group(2) or "Gi")[0]
    return value * {"M": 1 / 1024, "G": 1, "T": 1024}[unit]


def _up(value: float) -> str:
    return f"{math.ceil(value * 100) / 100:.2f}"


def diagnose(
    spec: BoxSpec,
    offers: list[Offer],
    deny: set[str],
    market: dict[str, MarketModel] | None,
) -> Diagnosis:
    under = [o for o in offers if o.usd_hr <= spec.max_usd_hr + 1e-9]
    if offers and not under:
        cheapest = min(o.usd_hr for o in offers)
        return Diagnosis(
            [
                f"{len(offers)} offer(s), cheapest ${cheapest:.2f}/h, "
                f"over your ${spec.max_usd_hr:.2f} cap"
            ],
            [f"--max-usd-hr {_up(cheapest)}"],
        )
    if under:
        return Diagnosis(
            [
                f"{len(under)} offer(s) under your cap came only from providers already "
                f"tried in this run: {', '.join(sorted({o.provider for o in under}))}"
            ],
            ["retry in a few minutes, or widen --gpu to other models"],
        )

    reasons: list[str] = []
    steps: list[str] = []
    if not spec.gpus:
        reasons.append("no provider bid on this CPU shape")
    elif market is None:
        reasons.append("no provider bid, and the Akash market data was unavailable")
    else:
        wanted = [m for m in spec.gpu_models if m != "any"] or sorted(market)
        workable = []
        for model in wanted:
            info = market.get(model)
            low = info.cheapest() if info else None
            if info is None or low is None:
                reasons.append(f"no free {model} on the network right now")
            elif low.min_usd_hr > spec.max_usd_hr + 1e-9:
                reasons.append(
                    f"the cheapest {model} is ${low.min_usd_hr:.2f}/h, "
                    f"over your ${spec.max_usd_hr:.2f} cap"
                )
            else:
                workable.append(info)
        if workable:
            names = ", ".join(f"{m.model} ({m.free} free)" for m in workable)
            reasons.append(
                f"{names} exist at your price, but none of those providers bid: "
                "the box is probably larger than what they have free"
            )
        else:
            need = min((market[m].ram_gi for m in wanted if m in market), default=24.0)
            options = []
            for info in market.values():
                variant = info.cheapest(need)
                if variant and variant.min_usd_hr <= spec.max_usd_hr + 1e-9:
                    options.append((variant.min_usd_hr, info.model, variant))
            for price, model, variant in sorted(options)[:3]:
                steps.append(
                    f"--gpu {model}   ({variant.free} free with {variant.ram_gi:g}Gi, "
                    f"from ${price:.2f}/h)"
                )
            priced = [
                (v.min_usd_hr, m)
                for m in wanted
                if m in market
                for v in [market[m].cheapest()]
                if v
            ]
            if priced:
                price, model = min(priced)
                steps.append(f"--max-usd-hr {_up(price)}   (for {model})")
    if spec.gpus > 1:
        steps.append("--gpus 1   (several free GPUs on one machine are rare)")
    if spec.persist:
        steps.append("drop --persist   (fewer providers offer persistent storage)")
    if _gi(spec.mem) > 32:
        steps.append("--mem 32Gi")
    if _gi(spec.disk) > 40:
        steps.append("--disk 40Gi")
    return Diagnosis(reasons, steps)
