from __future__ import annotations

import statistics
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Offer:
    provider: str
    gpu_model: str
    usd_hr: float
    uact: float
    gseq: int = 1
    oseq: int = 1
    ram_gi: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "gpu_model": self.gpu_model,
            "usd_hr": round(self.usd_hr, 4),
            "uact_per_block": self.uact,
            "ram_gi": self.ram_gi,
        }


WARM_PREMIUM = 1.25
HISTORY_DAYS = 14
RESTART_PENALTY_USD_HR = 0.05
CLOSE_UNCONFIRMED_PENALTY_USD_HR = 0.10
READY_S_PENALTY_USD_HR = 0.0005


@dataclass(frozen=True)
class ProviderHistory:
    started: int = 0
    failed_last: bool = False
    boot_s: float | None = None
    restarts_per_hour: float = 0.0
    close_unconfirmed: int = 0
    ready_s: float | None = None


def provider_history(
    rows: list[dict[str, Any]], image: str, now: float, days: float = HISTORY_DAYS
) -> dict[str, ProviderHistory]:
    since = now - days * 86400
    by: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        provider = str(row.get("provider") or "")
        if not provider or row.get("image") != image:
            continue
        if float(row.get("closed") or row.get("created") or 0) < since:
            continue
        if row.get("start_failed") and row.get("cause", "provider") != "provider":
            continue
        if row.get("start_failed") and row.get("kind") != "attempt":
            continue
        by.setdefault(provider, []).append(row)
    out = {}
    for provider, items in by.items():
        items.sort(key=lambda r: float(r.get("closed") or r.get("created") or 0))
        ok = [r for r in items if not r.get("start_failed")]
        boots = sorted(float(r["boot_s"]) for r in ok if r.get("boot_s"))
        readies = sorted(
            float(r["ready_after_s"]) for r in ok if r.get("ready_after_s") is not None
        )
        restarts = sum(int(r.get("restarts") or 0) for r in items)
        hours = sum(
            max(0.0, float(r["closed"]) - float(r["created"])) / 3600.0
            for r in items
            if r.get("closed") is not None and r.get("created") is not None
        )
        restarts_per_hour = (
            (restarts / hours if hours > 0.0 else float(restarts)) if restarts > 0 else 0.0
        )
        close_unconfirmed = sum(1 for r in items if r.get("phase") == "close_unconfirmed")
        out[provider] = ProviderHistory(
            started=len(ok),
            failed_last=bool(items[-1].get("start_failed")),
            boot_s=boots[len(boots) // 2] if boots else None,
            restarts_per_hour=restarts_per_hour,
            close_unconfirmed=close_unconfirmed,
            ready_s=float(statistics.median(readies)) if readies else None,
        )
    return out


def provider_score(
    offer: Offer, cheapest: float, history: ProviderHistory | None
) -> tuple[int, float]:
    """Score an offer as (tier, adjusted_usd_hr); lower is better."""
    if history is None:
        return (1, offer.usd_hr)
    if history.failed_last:
        tier = 2
    elif history.started and offer.usd_hr <= cheapest * WARM_PREMIUM + 1e-9:
        tier = 0
    else:
        tier = 1
    penalty = (
        RESTART_PENALTY_USD_HR * max(0.0, history.restarts_per_hour)
        + CLOSE_UNCONFIRMED_PENALTY_USD_HR * max(0, history.close_unconfirmed)
        + READY_S_PENALTY_USD_HR * max(0.0, history.ready_s or 0.0)
    )
    return (tier, offer.usd_hr + penalty)


def rank_offers(
    offers: list[Offer],
    max_usd_hr: float,
    deny: set[str],
    history: dict[str, ProviderHistory] | None = None,
) -> list[Offer]:
    usable = [
        offer
        for offer in offers
        if offer.usd_hr <= max_usd_hr + 1e-9 and offer.provider not in deny
    ]
    if not usable:
        return []
    history = history or {}
    cheapest = min(offer.usd_hr for offer in usable)
    return sorted(
        usable,
        key=lambda offer: provider_score(offer, cheapest, history.get(offer.provider)),
    )


def choose_offer(
    offers: list[Offer],
    max_usd_hr: float,
    deny: set[str],
    prefer: str | None = None,
    history: dict[str, ProviderHistory] | None = None,
) -> Offer | None:
    ranked = rank_offers(offers, max_usd_hr, deny, history)
    if not ranked:
        return None
    if prefer:
        preferred = [offer for offer in ranked if offer.provider == prefer]
        if preferred:
            return min(preferred, key=lambda offer: offer.usd_hr)
    return ranked[0]


def why_chosen(chosen: Offer, ranked: list[Offer], history: dict[str, ProviderHistory]) -> str:
    past = history.get(chosen.provider)
    cheapest = min(offer.usd_hr for offer in ranked)
    if past and past.started and chosen.usd_hr > cheapest + 1e-9:
        boot = f", ready in {round(past.boot_s)}s last time" if past.boot_s else ""
        return f"started this image {past.started}x before{boot}; preferred over ${cheapest:.2f}/h"
    skipped = [o.provider for o in ranked if (h := history.get(o.provider)) and h.failed_last]
    if skipped and chosen.provider not in skipped:
        return f"skipped {len(skipped)} provider(s) that failed to start this image recently"
    return ""


def budget_allows(spent: float, live: float, worst: float, daily: float | None) -> bool:
    return daily is None or spent + live + worst <= daily + 1e-9
