from __future__ import annotations

from typing import Any

from ..kernel.accounting import Rates, attempt_spend, worst_case_spend
from ..kernel.records import RunRecord
from ..kernel.state import BoxPhase

FUNDING = {
    "trial": "Akash trial credit (the account is in its trial)",
    "balance": "your Akash balance",
    "unknown": "unknown (Akash did not say)",
}


def clock(seconds: float) -> str:
    whole = max(0, int(seconds))
    return f"{whole // 60:02d}:{whole % 60:02d}"


def box_view(record: RunRecord, rates: Rates, now: float) -> dict[str, Any]:
    cur = record.current
    usd_hr = rates.usd_hr(cur.uact) if cur is not None else 0.0
    return {
        "id": record.name,
        "name": record.name,
        "run_id": record.run,
        "state": phase_label(record),
        "dseq": cur.dseq if cur is not None else None,
        "provider": cur.provider if cur is not None else "",
        "gpu": (cur.gpu if cur is not None and cur.gpu else record.spec.gpu_label),
        "url": cur.url if cur is not None and cur.phase is BoxPhase.READY else "",
        "usd_hr": round(usd_hr, 6),
        "hours": record.spec.hours,
        "deadline": record.deadline,
        "boot_id": cur.boot_id if cur is not None else "",
        "restarts": cur.restarts if cur is not None else 0,
        "attempts": len(record.attempts),
        "spent_usd": round(worst_case_spend(record.cost(), rates, now), 6),
        "chain": cur.state.chain.value if cur is not None else "unknown",
        "provider_obs": cur.state.provider.value if cur is not None else "unseen",
        "cancelled_by": record.cancel.describe() if record.cancel else None,
        "note": record.note,
    }


def phase_label(record: RunRecord) -> str:
    cur = record.current
    if cur is None:
        return "intent"
    if record.ended is not None:
        return "closed" if cur.phase is BoxPhase.CLOSED else cur.phase.value
    return cur.phase.value


def receipt(
    record: RunRecord, rates: Rates, now: float, funding: str, outputs: list[str]
) -> dict[str, Any]:
    cur = record.current
    attempts = [
        {
            "epoch": a.epoch,
            "dseq": a.dseq,
            "provider": a.provider,
            "phase": a.phase.value,
            "usd_hr": round(rates.usd_hr(a.uact), 6),
            "uact_per_block": a.uact,
            "cost_usd": round(attempt_spend(a.cost(), rates, now), 6),
            "cause": a.cause,
            "reason": a.reason,
        }
        for a in record.attempts
    ]
    end = max([a.closed_at for a in record.attempts if a.closed_at is not None] or [now])
    return {
        "box": record.name,
        "run_id": record.run,
        "gpu": cur.gpu if cur is not None and cur.gpu else record.spec.gpu_label,
        "provider": cur.provider if cur is not None else "",
        "usd_hr": round(rates.usd_hr(cur.uact), 6) if cur is not None else 0.0,
        "wall_s": round(end - record.created, 1),
        "cost_usd": round(worst_case_spend(record.cost(), rates, now), 6),
        "attempts": attempts,
        "closed_verified": all(
            a.phase in (BoxPhase.CLOSED, BoxPhase.ABANDONED) for a in record.attempts
        ),
        "block_seconds": rates.block.seconds,
        "block_source": rates.block.source,
        "funding": funding,
        "outputs": outputs,
    }
