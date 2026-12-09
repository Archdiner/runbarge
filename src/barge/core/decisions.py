from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from ..backends.base import Offer


class OutcomeKind(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    RUNNING = "running"
    LOST = "lost"
    UNREACHABLE = "unreachable"
    START_TIMEOUT = "start_timeout"
    NO_BID = "no_bid"
    OVER_BUDGET = "over_budget"
    CLOSE_FAILED = "close_failed"


EXIT_CODES = {
    OutcomeKind.SUCCEEDED: 0,
    OutcomeKind.LOST: 3,
    OutcomeKind.UNREACHABLE: 4,
    OutcomeKind.START_TIMEOUT: 4,
    OutcomeKind.NO_BID: 4,
    OutcomeKind.OVER_BUDGET: 4,
    OutcomeKind.CLOSE_FAILED: 5,
}


@dataclass(frozen=True)
class JobOutcome:
    kind: OutcomeKind
    exit_code: int | None = None
    reason: str = ""

    @property
    def code(self) -> int:
        if self.kind is OutcomeKind.FAILED:
            return int(self.exit_code or 1)
        return EXIT_CODES.get(self.kind, 1)

    @property
    def succeeded(self) -> bool:
        return self.kind is OutcomeKind.SUCCEEDED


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


def job_outcome(info: dict[str, Any]) -> JobOutcome:
    if info.get("unknown") or info.get("lost"):
        return JobOutcome(OutcomeKind.LOST, reason="job lost to a restart")
    if info.get("running"):
        return JobOutcome(OutcomeKind.RUNNING)
    exit_code = info.get("exit")
    if exit_code is None:
        return JobOutcome(OutcomeKind.LOST, reason="exit code was never written")
    if int(exit_code) == 0:
        return JobOutcome(OutcomeKind.SUCCEEDED, exit_code=0)
    return JobOutcome(OutcomeKind.FAILED, exit_code=int(exit_code))
