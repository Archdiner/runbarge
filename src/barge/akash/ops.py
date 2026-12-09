from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Generic, TypeVar, final

from ..kernel.budget import ExecutionBudget
from ..kernel.outcome import DeadlineExceeded

T = TypeVar("T")

PER_TRY_TIMEOUT_S = 60.0
BACKOFF_S = (1.0, 2.0, 4.0, 8.0, 15.0)


class TransientError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"HTTP {status}: {message}" if status else message)
        self.status = status
        self.message = message


class DefinitiveError(Exception):
    def __init__(self, status: int, message: str, code: str = "") -> None:
        super().__init__(f"HTTP {status} {code}: {message}".replace("  ", " "))
        self.status = status
        self.message = message
        self.code = code


@final
@dataclass(frozen=True)
class IdempotentOp(Generic[T]):
    name: str
    call: Callable[[float], T]


@final
@dataclass(frozen=True)
class MutatingOp(Generic[T]):
    name: str
    call: Callable[[float], T]


def _try_timeout(budget: ExecutionBudget) -> float:
    left = budget.remaining()
    if left <= 0:
        raise DeadlineExceeded("the command deadline passed before the request")
    return min(PER_TRY_TIMEOUT_S, left)


def retry(op: IdempotentOp[T], budget: ExecutionBudget) -> T:
    attempt = 0
    while True:
        timeout = _try_timeout(budget)
        try:
            return op.call(timeout)
        except TransientError as exc:
            delay = BACKOFF_S[min(attempt, len(BACKOFF_S) - 1)]
            if budget.remaining() <= delay:
                raise DeadlineExceeded(f"{op.name} kept failing until the deadline: {exc}") from exc
            budget.sleep(delay)
            attempt += 1


def once(op: MutatingOp[T], budget: ExecutionBudget) -> T:
    return op.call(_try_timeout(budget))
