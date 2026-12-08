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


def choose_offer(
    offers: list[Offer],
    max_usd_hr: float,
    deny: set[str],
    prefer: str | None = None,
) -> Offer | None:
    usable = [
        offer
        for offer in offers
        if offer.usd_hr <= max_usd_hr + 1e-9 and offer.provider not in deny
    ]
    if not usable:
        return None
    if prefer:
        preferred = [offer for offer in usable if offer.provider == prefer]
        if preferred:
            return min(preferred, key=lambda offer: offer.usd_hr)
    return min(usable, key=lambda offer: offer.usd_hr)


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
