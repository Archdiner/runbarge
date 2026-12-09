from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class Kind(StrEnum):
    OK = "ok"
    JOB_FAILED = "job_failed"
    INVALID_INPUT = "invalid_input"
    JOB_LOST = "job_lost"
    BOX_UNREACHABLE = "box_unreachable"
    CLOSE_UNCONFIRMED = "close_unconfirmed"
    BUDGET_EXCEEDED = "budget_exceeded"
    DOWNLOAD_FAILED = "download_failed"
    PARTIAL_INVENTORY = "partial_inventory"
    CORRUPT_STATE = "corrupt_state"
    NO_OFFER = "no_offer"
    START_FAILED = "start_failed"
    CANCELLED = "cancelled"
    AKASH_REJECTED = "akash_rejected"
    NOT_FOUND = "not_found"
    UNEXPECTED_SPEND = "unexpected_spend"


EXIT_CODES: Mapping[Kind, int] = {
    Kind.OK: 0,
    Kind.JOB_FAILED: 1,
    Kind.INVALID_INPUT: 2,
    Kind.JOB_LOST: 3,
    Kind.BOX_UNREACHABLE: 4,
    Kind.CLOSE_UNCONFIRMED: 5,
    Kind.BUDGET_EXCEEDED: 6,
    Kind.DOWNLOAD_FAILED: 7,
    Kind.PARTIAL_INVENTORY: 8,
    Kind.CORRUPT_STATE: 9,
    Kind.NO_OFFER: 10,
    Kind.START_FAILED: 11,
    Kind.CANCELLED: 12,
    Kind.AKASH_REJECTED: 13,
    Kind.NOT_FOUND: 14,
    Kind.UNEXPECTED_SPEND: 15,
}

SIGNAL_BASE = 128
RESERVED_KEYS = frozenset({"outcome", "exit_code", "message", "next"})


def signal_exit(signum: int) -> int:
    return SIGNAL_BASE + signum


@dataclass(frozen=True)
class Outcome:
    kind: Kind
    data: Mapping[str, Any] = field(default_factory=dict)
    message: str = ""
    next_steps: tuple[str, ...] = ()

    @property
    def exit_code(self) -> int:
        return EXIT_CODES[self.kind]

    @property
    def ok(self) -> bool:
        return self.kind is Kind.OK

    def to_json(self) -> dict[str, Any]:
        clash = RESERVED_KEYS & set(self.data)
        if clash:
            raise ValueError(f"outcome data uses reserved keys {sorted(clash)}")
        return {
            **dict(self.data),
            "outcome": self.kind.value,
            "exit_code": self.exit_code,
            "message": self.message,
            "next": list(self.next_steps),
        }


def ok(data: Mapping[str, Any] | None = None, message: str = "") -> Outcome:
    return Outcome(Kind.OK, dict(data or {}), message)


class Failure(Exception):
    kind: Kind = Kind.START_FAILED

    def __init__(
        self,
        message: str,
        next_steps: tuple[str, ...] | list[str] = (),
        data: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.next_steps = tuple(next_steps)
        self.data = dict(data or {})

    def outcome(self) -> Outcome:
        return Outcome(self.kind, self.data, self.message, self.next_steps)


class InvalidInput(Failure):
    kind = Kind.INVALID_INPUT


class NotFound(Failure):
    kind = Kind.NOT_FOUND


class CorruptState(Failure):
    kind = Kind.CORRUPT_STATE


class JobFailed(Failure):
    kind = Kind.JOB_FAILED


class JobLost(Failure):
    kind = Kind.JOB_LOST


class BoxUnreachable(Failure):
    kind = Kind.BOX_UNREACHABLE


class CloseUnconfirmed(Failure):
    kind = Kind.CLOSE_UNCONFIRMED


class BudgetExceeded(Failure):
    kind = Kind.BUDGET_EXCEEDED


class DownloadFailed(Failure):
    kind = Kind.DOWNLOAD_FAILED


class NoOffer(Failure):
    kind = Kind.NO_OFFER


class StartFailed(Failure):
    kind = Kind.START_FAILED


class BootFailed(StartFailed):
    pass


class SetupFailed(StartFailed):
    pass


class Cancelled(Failure):
    kind = Kind.CANCELLED


class AkashRejected(Failure):
    kind = Kind.AKASH_REJECTED


class DeadlineExceeded(StartFailed):
    pass
