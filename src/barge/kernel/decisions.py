from __future__ import annotations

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


@dataclass(frozen=True)
class ProviderHistory:
    started: int = 0
    failed_last: bool = False
    boot_s: float | None = None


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
        out[provider] = ProviderHistory(
            started=len(ok),
            failed_last=bool(items[-1].get("start_failed")),
            boot_s=boots[len(boots) // 2] if boots else None,
        )
    return out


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

    def tier(offer: Offer) -> int:
        past = history.get(offer.provider)
        if past is None:
            return 1
        if past.failed_last:
            return 2
        if past.started and offer.usd_hr <= cheapest * WARM_PREMIUM + 1e-9:
            return 0
        return 1

    return sorted(usable, key=lambda offer: (tier(offer), offer.usd_hr))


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
