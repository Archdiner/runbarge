"""USD per hour from uact per block.

Calibrated from escrow on 2026-12-08: a block is about 7.5 s and 1 ACT is
about $1. Both are configurable because the chain can change them.
"""

from __future__ import annotations


def usd_hr(uact_per_block: float, block_seconds: float = 7.5, usd_per_act: float = 1.0) -> float:
    return float(uact_per_block) * 3600.0 / float(block_seconds) / 1e6 * float(usd_per_act)


def uact_for_usd_hr(usd_per_hour: float, block_seconds: float = 7.5, usd_per_act: float = 1.0) -> int:
    """The SDL price ceiling: the most we will pay per block."""
    value = float(usd_per_hour) * 1e6 * float(block_seconds) / 3600.0 / float(usd_per_act)
    return max(1, int(round(value)))


def worst_case_usd(max_usd_hr: float, hours: float) -> float:
    return round(float(max_usd_hr) * float(hours), 4)
