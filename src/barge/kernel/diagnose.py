from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from .decisions import Offer
from .sdl import split_gpu_model
from .spec import BoxSpec

GIB = float(1024**3)


@dataclass(frozen=True)
class Variant:
    ram_gi: float
    free: int
    total: int
    min_usd_hr: float
    avg_usd_hr: float = math.inf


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

    def matching_ram(self, req_ram: float) -> list[Variant]:
        return [v for v in self.variants if v.free and abs(v.ram_gi - req_ram) < 1.0]

    def untagged(self) -> list[Variant]:
        return [v for v in self.variants if v.free and v.ram_gi <= 0.0]

    def other_ram(self, req_ram: float) -> list[Variant]:
        return [
            v for v in self.variants if v.free and v.ram_gi > 0.0 and abs(v.ram_gi - req_ram) >= 1.0
        ]


@dataclass(frozen=True)
class ProviderCap:
    provider: str
    gpu_models: tuple[tuple[str, float | None], ...]
    free_gpus: int
    free_cpu: float
    free_mem_gi: float
    free_disk_gi: float
    free_persist_gi: float
    supports_persist: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "gpu_models": [
                {"model": m, "ram_gi": None if r is None else round(r, 1)}
                for m, r in self.gpu_models
            ],
            "free_gpus": self.free_gpus,
            "free_cpu": round(self.free_cpu, 1),
            "free_mem_gi": round(self.free_mem_gi, 1),
            "free_disk_gi": round(self.free_disk_gi, 1),
            "free_persist_gi": round(self.free_persist_gi, 1),
            "supports_persist": self.supports_persist,
        }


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
        price_obj = item.get("price") or {}
        price = price_obj.get("min")
        avg = price_obj.get("weightedAverage") or price_obj.get("avg") or price
        variants.setdefault(str(item.get("model") or "").lower(), []).append(
            Variant(
                ram_gi=_gi(str(item.get("ram") or "")),
                free=int(avail.get("available") or 0),
                total=int(avail.get("total") or 0),
                min_usd_hr=float(price) if price is not None else math.inf,
                avg_usd_hr=float(avg) if avg is not None else math.inf,
            )
        )
    return {model: MarketModel(model, tuple(found)) for model, found in variants.items()}


def _dict(obj: Any) -> dict[str, Any]:
    return obj if isinstance(obj, dict) else {}


def providers_from_api(payload: Any) -> tuple[ProviderCap, ...]:
    if not isinstance(payload, list):
        return ()
    out: list[ProviderCap] = []
    for raw in payload:
        if not isinstance(raw, dict) or not raw.get("isOnline"):
            continue
        owner = str(raw.get("owner") or "").strip()
        if not owner:
            continue
        stats = _dict(raw.get("stats"))
        gpu_stats = _dict(stats.get("gpu"))
        cpu_stats = _dict(stats.get("cpu"))
        mem_stats = _dict(stats.get("memory"))
        stor_stats = _dict(stats.get("storage"))
        eph_stats = _dict(stor_stats.get("ephemeral"))
        per_stats = _dict(stor_stats.get("persistent"))
        models: list[tuple[str, float | None]] = []
        for entry in raw.get("gpuModels") or []:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("vendor") or "nvidia").lower() != "nvidia":
                continue
            name = str(entry.get("model") or "").strip().lower()
            if not name:
                continue
            ram_raw = entry.get("ram")
            ram_val = _gi(str(ram_raw)) if ram_raw else 0.0
            models.append((name, ram_val if ram_val > 0 else None))
        free_gpus = int(gpu_stats.get("available") or 0)
        free_cpu = float(cpu_stats.get("available") or 0.0) / 1000.0
        free_mem_gi = float(mem_stats.get("available") or 0.0) / GIB
        free_disk_gi = float(eph_stats.get("available") or 0.0) / GIB
        free_persist_gi = float(per_stats.get("available") or 0.0) / GIB
        supports_persist = bool(raw.get("featPersistentStorage")) or free_persist_gi > 0
        out.append(
            ProviderCap(
                provider=owner,
                gpu_models=tuple(models),
                free_gpus=free_gpus,
                free_cpu=free_cpu,
                free_mem_gi=free_mem_gi,
                free_disk_gi=free_disk_gi,
                free_persist_gi=free_persist_gi,
                supports_persist=supports_persist,
            )
        )
    return tuple(out)


def matching_providers(
    providers: Sequence[ProviderCap],
    gpu_models: Sequence[str],
    *,
    deny: set[str] | None = None,
    require_free_gpus: int = 1,
    strict_ram: bool = True,
) -> list[ProviderCap]:
    blocked = deny or set()
    wanted = [split_gpu_model(m.lower()) for m in gpu_models if m != "any"]
    out: list[ProviderCap] = []
    for cap in providers:
        if cap.provider in blocked or cap.free_gpus < require_free_gpus:
            continue
        if not wanted:
            if require_free_gpus == 0 or cap.gpu_models:
                out.append(cap)
            continue
        matched = False
        for req_name, req_ram_str in wanted:
            req_ram = _gi(req_ram_str) if req_ram_str else 0.0
            for pname, pram in cap.gpu_models:
                if pname != req_name:
                    continue
                if req_ram <= 0 or not strict_ram:
                    matched = True
                    break
                if pram is not None and abs(pram - req_ram) < 1.0:
                    matched = True
                    break
            if matched:
                break
        if matched:
            out.append(cap)
    return sorted(out, key=lambda c: (-c.free_gpus, -c.free_cpu, -c.free_mem_gi))


def _gi(size: str) -> float:
    match = re.match(r"([\d.]+)\s*([GMT]i?)?", size or "")
    if not match:
        return 0.0
    value = float(match.group(1))
    unit = (match.group(2) or "Gi")[0]
    return value * {"M": 1 / 1024, "G": 1, "T": 1024}[unit]


def _up(value: float) -> str:
    return f"{math.ceil(value * 100) / 100:.2f}"


def _floor_int(value: float, minimum: int = 1) -> int:
    return max(minimum, math.floor(value))


def _capacity_hints(
    spec: BoxSpec,
    providers: Sequence[ProviderCap] | None,
    deny: set[str],
    reasons: list[str],
    steps: list[str],
) -> None:
    req_mem = _gi(spec.mem)
    req_disk = _gi(spec.disk)
    req_persist = _gi(spec.persist) if spec.persist else 0.0
    if providers is not None:
        matched = matching_providers(
            providers,
            spec.gpu_models if spec.gpus else (),
            deny=deny,
            require_free_gpus=1 if spec.gpus else 0,
            strict_ram=True,
        )
        if not matched and spec.gpus:
            matched = matching_providers(
                providers,
                spec.gpu_models,
                deny=deny,
                require_free_gpus=1,
                strict_ram=False,
            )
        if matched:
            best = max(
                matched,
                key=lambda c: (
                    c.free_gpus >= spec.gpus,
                    min(c.free_cpu, spec.cpu),
                    min(c.free_mem_gi, req_mem),
                    min(c.free_disk_gi, req_disk),
                    c.free_persist_gi if req_persist else 0.0,
                ),
            )
            persist_label = f"{best.free_persist_gi:.0f}Gi" if best.supports_persist else "none"
            reasons.append(
                f"largest free matching provider has gpus={best.free_gpus}, "
                f"cpu={best.free_cpu:.0f}, mem={best.free_mem_gi:.0f}Gi, "
                f"disk={best.free_disk_gi:.0f}Gi, persist={persist_label}"
            )
            flags: list[str] = []
            if spec.gpus > best.free_gpus and best.free_gpus >= 1:
                flags.append(f"--gpus {best.free_gpus}")
            if spec.cpu > best.free_cpu and best.free_cpu >= 1:
                flags.append(f"--cpu {_floor_int(best.free_cpu)}")
            if req_mem > best.free_mem_gi and best.free_mem_gi >= 1:
                flags.append(f"--mem {_floor_int(best.free_mem_gi)}Gi")
            if req_disk > best.free_disk_gi and best.free_disk_gi >= 1:
                flags.append(f"--disk {_floor_int(best.free_disk_gi)}Gi")
            if req_persist > 0:
                if not best.supports_persist or best.free_persist_gi < 1:
                    flags.append("(drop --persist)")
                elif req_persist > best.free_persist_gi:
                    flags.append(f"--persist {_floor_int(best.free_persist_gi)}Gi")
            if flags:
                steps.append(" ".join(flags))
            return

    if spec.gpus > 1:
        steps.append("--gpus 1   (several free GPUs on one machine are rare)")
    if spec.persist:
        steps.append("drop --persist   (fewer providers offer persistent storage)")
    if spec.cpu > 4:
        steps.append("--cpu 4")
    if req_mem > 32:
        steps.append("--mem 32Gi")
    if req_disk > 40:
        steps.append("--disk 40Gi")


def diagnose(
    spec: BoxSpec,
    offers: list[Offer],
    deny: set[str],
    market: dict[str, MarketModel] | None,
    providers: Sequence[ProviderCap] | None = None,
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
        wanted_raw = [m for m in spec.gpu_models if m != "any"] or sorted(market)
        workable: list[tuple[str, int]] = []
        base_wanted: list[str] = []
        for raw_model in wanted_raw:
            base, ram_str = split_gpu_model(raw_model.lower())
            base_wanted.append(base)
            req_ram = _gi(ram_str) if ram_str else 0.0
            info = market.get(base)
            if req_ram > 0:
                matched = info.matching_ram(req_ram) if info else []
                untagged = info.untagged() if info else []
                others = info.other_ram(req_ram) if info else []
                untagged_prov_gpus = (
                    sum(
                        p.free_gpus
                        for p in providers
                        if p.provider not in deny
                        and any(pm == base and pr is None for pm, pr in p.gpu_models)
                    )
                    if providers is not None
                    else 0
                )
                untagged_free = max(sum(v.free for v in untagged), untagged_prov_gpus)
                if matched:
                    low = min(matched, key=lambda v: v.min_usd_hr)
                    if low.min_usd_hr > spec.max_usd_hr + 1e-9:
                        reasons.append(
                            f"the cheapest {raw_model} is ${low.min_usd_hr:.2f}/h, "
                            f"over your ${spec.max_usd_hr:.2f} cap"
                        )
                    else:
                        workable.append((raw_model, sum(v.free for v in matched)))
                else:
                    extras: list[str] = []
                    if untagged_free:
                        extras.append(f"{untagged_free} untagged {base} (ram_gi=null)")
                    for v in sorted(others, key=lambda x: x.min_usd_hr):
                        price_note = (
                            f" from ${v.min_usd_hr:.2f}/h" if math.isfinite(v.min_usd_hr) else ""
                        )
                        extras.append(f"{v.free} {base}:{v.ram_gi:g}Gi{price_note}")
                    if extras:
                        reasons.append(
                            f"0 free {raw_model} on the network, but {', '.join(extras)} free"
                        )
                        hint = f"--gpu {base}   (matches untagged ram_gi=null or other VRAM sizes)"
                        if hint not in steps:
                            steps.append(hint)
                    else:
                        reasons.append(f"no free {raw_model} on the network right now")
            else:
                best_v = info.cheapest() if info else None
                if info is None or best_v is None:
                    reasons.append(f"no free {base} on the network right now")
                elif best_v.min_usd_hr > spec.max_usd_hr + 1e-9:
                    reasons.append(
                        f"the cheapest {base} is ${best_v.min_usd_hr:.2f}/h, "
                        f"over your ${spec.max_usd_hr:.2f} cap"
                    )
                else:
                    workable.append((base, info.free))
        if workable:
            names = ", ".join(f"{name} ({free} free)" for name, free in workable)
            reasons.append(
                f"{names} exist at your price, but none of those providers bid: "
                "the box is probably larger than what they have free"
            )
        else:
            need = min((market[m].ram_gi for m in base_wanted if m in market), default=24.0)
            options = []
            for info in market.values():
                variant = info.cheapest(need)
                if variant and variant.min_usd_hr <= spec.max_usd_hr + 1e-9:
                    options.append((variant.min_usd_hr, info.model, variant))
            for price, model, variant in sorted(options)[:3]:
                ram_note = f" with {variant.ram_gi:g}Gi" if variant.ram_gi > 0 else ""
                steps.append(
                    f"--gpu {model}   ({variant.free} free{ram_note}, from ${price:.2f}/h)"
                )
            priced = [
                (v.min_usd_hr, m)
                for m in base_wanted
                if m in market
                for v in [market[m].cheapest()]
                if v
            ]
            if priced:
                price, model = min(priced)
                steps.append(f"--max-usd-hr {_up(price)}   (for {model})")
    _capacity_hints(spec, providers, deny, reasons, steps)
    return Diagnosis(reasons, steps)
