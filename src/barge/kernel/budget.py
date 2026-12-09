from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Protocol

from .accounting import Rates
from .outcome import DeadlineExceeded


class Clock(Protocol):
    def now(self) -> float: ...

    def sleep(self, seconds: float) -> None: ...


@dataclass(frozen=True)
class ExecutionBudget:
    deadline: float
    clock: Clock
    max_usd: float | None = None
    max_usd_hr: float | None = None
    rates: Rates | None = None

    def now(self) -> float:
        return self.clock.now()

    def remaining(self) -> float:
        return max(0.0, self.deadline - self.clock.now())

    def expired(self) -> bool:
        return self.clock.now() >= self.deadline

    def check(self, what: str) -> None:
        if self.expired():
            raise DeadlineExceeded(f"{what}: the command deadline passed")

    def within(self, seconds: float) -> ExecutionBudget:
        return replace(self, deadline=min(self.deadline, self.clock.now() + seconds))

    def sleep(self, seconds: float) -> None:
        self.clock.sleep(max(0.0, min(seconds, self.remaining())))

    def with_rates(self, rates: Rates) -> ExecutionBudget:
        return replace(self, rates=rates)
