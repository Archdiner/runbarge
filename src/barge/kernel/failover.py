from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from .accounting import (
    SECONDS_PER_HOUR,
    Rates,
    RunCost,
    remaining_budget,
    runtime_hours_for_attempt,
)
from .outcome import Kind

MIN_FAILOVER_RUNTIME_S = 120.0


class FailureClass(StrEnum):
    PROVIDER_DEATH = "provider_death"
    USER_CODE_FAILURE = "user_code_failure"
    IMAGE_FAILURE = "image_failure"
    BUDGET_CAP = "budget_cap"
    CANCELLED = "cancelled"


def classify_failure(
    exc_kind: Kind,
    job_exit: int | None = None,
    is_boot_or_setup: bool = False,
) -> FailureClass:
    """Classify a failure into a pure failover eligibility bucket."""
    if is_boot_or_setup:
        return FailureClass.IMAGE_FAILURE
    if exc_kind is Kind.BUDGET_EXCEEDED:
        return FailureClass.BUDGET_CAP
    if exc_kind is Kind.CANCELLED:
        return FailureClass.CANCELLED
    if exc_kind is Kind.JOB_FAILED:
        if job_exit is None or job_exit != 0:
            return FailureClass.USER_CODE_FAILURE
        return FailureClass.USER_CODE_FAILURE
    if exc_kind in (Kind.JOB_LOST, Kind.BOX_UNREACHABLE, Kind.START_FAILED):
        return FailureClass.PROVIDER_DEATH
    return FailureClass.USER_CODE_FAILURE


@dataclass(frozen=True)
class FailoverDecision:
    should_failover: bool
    reason: str
    next_epoch: int | None
    remaining_budget_usd: float | None
    runtime_hours: float


def decide_failover(
    run: RunCost,
    rates: Rates,
    now: float,
    deadline: float,
    failure: FailureClass,
    current_epoch: int,
    max_epochs: int,
) -> FailoverDecision:
    """Decide whether to advance to the next failover epoch without breaching budget or deadline."""
    left = remaining_budget(run, rates, now)
    hours_left = max(0.0, (deadline - now) / SECONDS_PER_HOUR)
    runtime = runtime_hours_for_attempt(run, rates, now, hours_left)
    if failure is not FailureClass.PROVIDER_DEATH:
        return FailoverDecision(
            should_failover=False,
            reason=f"failure {failure.value} is not eligible for failover",
            next_epoch=None,
            remaining_budget_usd=left,
            runtime_hours=0.0,
        )
    if current_epoch + 1 >= max_epochs:
        return FailoverDecision(
            should_failover=False,
            reason=f"epoch cap reached ({current_epoch + 1}/{max_epochs})",
            next_epoch=None,
            remaining_budget_usd=left,
            runtime_hours=0.0,
        )
    if runtime * SECONDS_PER_HOUR < MIN_FAILOVER_RUNTIME_S:
        return FailoverDecision(
            should_failover=False,
            reason="insufficient budget or time left for failover",
            next_epoch=None,
            remaining_budget_usd=left,
            runtime_hours=runtime,
        )
    return FailoverDecision(
        should_failover=True,
        reason="provider death; advancing epoch",
        next_epoch=current_epoch + 1,
        remaining_budget_usd=left,
        runtime_hours=runtime,
    )


def fenced_epoch_valid(active_epoch: int, writer_epoch: int) -> bool:
    """Return True only when a checkpoint writer belongs to the currently active epoch."""
    return writer_epoch == active_epoch
