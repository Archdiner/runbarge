from __future__ import annotations

import math
from dataclasses import dataclass

from .outcome import InvalidInput
from .state import BoxPhase

SECONDS_PER_HOUR = 3600.0
MICRO = 1e6
MIN_BLOCK_S = 1.0
MAX_BLOCK_S = 30.0


@dataclass(frozen=True)
class BlockTime:
    seconds: float
    source: str
    samples: int = 0

    def __post_init__(self) -> None:
        if not MIN_BLOCK_S <= self.seconds <= MAX_BLOCK_S:
            raise InvalidInput(
                f"block time {self.seconds}s is outside {MIN_BLOCK_S} to {MAX_BLOCK_S}s"
            )


@dataclass(frozen=True)
class Rates:
    block: BlockTime
    usd_per_act: float = 1.0

    def usd_hr(self, uact_per_block: float) -> float:
        blocks_per_hour = SECONDS_PER_HOUR / self.block.seconds
        return float(uact_per_block) * blocks_per_hour / MICRO * self.usd_per_act

    def uact_ceiling(self, max_usd_hr: float) -> int:
        blocks_per_hour = SECONDS_PER_HOUR / self.block.seconds
        return max(1, int(max_usd_hr * MICRO / blocks_per_hour / self.usd_per_act))


@dataclass(frozen=True)
class AttemptCost:
    epoch: int
    phase: BoxPhase
    uact_per_block: float
    leased_at: float | None
    closed_at: float | None
    runtime_deadline: float


@dataclass(frozen=True)
class RunCost:
    attempts: tuple[AttemptCost, ...]
    budget_usd: float | None
    max_usd_hr: float


def attempt_billable_end(attempt: AttemptCost, now: float) -> float:
    if attempt.phase is BoxPhase.CLOSED and attempt.closed_at is not None:
        return min(attempt.closed_at, attempt.runtime_deadline)
    if attempt.phase is BoxPhase.CLOSE_UNCONFIRMED:
        return attempt.runtime_deadline
    return min(now, attempt.runtime_deadline)


def attempt_spend(attempt: AttemptCost, rates: Rates, now: float) -> float:
    if attempt.leased_at is None or attempt.uact_per_block <= 0:
        return 0.0
    seconds = max(0.0, attempt_billable_end(attempt, now) - attempt.leased_at)
    return rates.usd_hr(attempt.uact_per_block) * seconds / SECONDS_PER_HOUR


def worst_case_spend(run: RunCost, rates: Rates, now: float) -> float:
    return sum(attempt_spend(a, rates, now) for a in run.attempts)


def remaining_budget(run: RunCost, rates: Rates, now: float) -> float | None:
    if run.budget_usd is None:
        return None
    return run.budget_usd - worst_case_spend(run, rates, now)


def runtime_hours_for_attempt(run: RunCost, rates: Rates, now: float, hours_left: float) -> float:
    left = remaining_budget(run, rates, now)
    if left is None:
        return hours_left
    return max(0.0, min(hours_left, left / run.max_usd_hr))


def runtime_limit_hours(hours: float) -> int:
    return max(1, math.ceil(hours))


def budget_exhausted(run: RunCost, rates: Rates, horizon: float) -> bool:
    left = remaining_budget(run, rates, horizon)
    return left is not None and left <= 0.0
