from __future__ import annotations

import datetime
import time

from ..kernel.accounting import BlockTime
from ..kernel.budget import ExecutionBudget
from ..kernel.outcome import DeadlineExceeded, InvalidInput
from .console import Console
from .ops import DefinitiveError, TransientError, retry

FALLBACK_BLOCK_S = 6.0
CALIBRATION_BLOCKS = 30
CALIBRATION_WINDOW_S = 20.0


class SystemClock:
    def now(self) -> float:
        return time.time()

    def sleep(self, seconds: float) -> None:
        if seconds > 0:
            time.sleep(seconds)


def utc_day(stamp: float) -> str:
    return datetime.datetime.fromtimestamp(stamp, datetime.UTC).strftime("%Y-%m-%d")


def configured_block_time(seconds: float | None) -> BlockTime | None:
    if seconds is None:
        return None
    return BlockTime(seconds, "configured")


def fallback_block_time() -> BlockTime:
    return BlockTime(FALLBACK_BLOCK_S, "fallback")


def measure_block_time(console: Console, budget: ExecutionBudget) -> BlockTime | None:
    try:
        stamps = retry(console.block_times(CALIBRATION_BLOCKS), budget.within(CALIBRATION_WINDOW_S))
    except (TransientError, DefinitiveError, DeadlineExceeded, ValueError):
        return None
    if len(stamps) < 2:
        return None
    gap = (stamps[-1] - stamps[0]) / (len(stamps) - 1)
    try:
        return BlockTime(round(gap, 3), "measured", len(stamps))
    except InvalidInput:
        return None
