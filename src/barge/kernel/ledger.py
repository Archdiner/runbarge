from __future__ import annotations

import datetime as _dt
import statistics
from typing import Any


def _day(ts: float) -> str:
    stamp = _dt.datetime.fromtimestamp(ts, _dt.UTC)
    return stamp.strftime("%Y-%m-%d")


def spend_summary(
    rows: list[dict[str, Any]],
    open_boxes: list[dict[str, Any]],
    now: float,
    actual: dict[str, float] | None = None,
    account_days: dict[str, float] | None = None,
) -> dict[str, Any]:
    actual = actual or {}
    account_days = account_days or {}
    today = _day(now)
    week_start = now - 7 * 86400
    items = []
    for row in rows:
        closed = float(row.get("closed") or row.get("created") or 0)
        if closed < week_start:
            continue
        dseq = str(row.get("dseq") or "")
        est = float(row.get("est_cost_usd") or 0)
        items.append(
            {
                "box": row.get("id"),
                "kind": row.get("kind") or "box",
                "dseq": dseq or None,
                "provider": row.get("provider") or None,
                "gpu": row.get("gpu"),
                "day": _day(closed),
                "est_usd": round(est, 4),
                "actual_usd": actual.get(dseq) if dseq else None,
                "note": row.get("note") or "",
                "start_failed": bool(row.get("start_failed")),
            }
        )
    live = list(open_boxes)

    def total(selected: list[dict[str, Any]]) -> float:
        paid = [i["actual_usd"] if i["actual_usd"] is not None else i["est_usd"] for i in selected]
        return round(
            sum(float(x) for x in paid),
            4,
        )

    todays = [i for i in items if i["day"] == today]
    live_usd = round(sum(b["so_far_usd"] for b in live), 4)
    return {
        "today_usd": round(total(todays) + live_usd, 4),
        "week_usd": round(total(items) + live_usd, 4),
        "never_ready_usd": total([i for i in items if i["start_failed"]]),
        "account_today_usd": account_days.get(today),
        "account_week_usd": round(sum(account_days.values()), 4) if account_days else None,
        "open": live,
        "items": items,
        "note": (
            "actual_usd is what Akash billed; est_usd is barge's estimate from the bid. "
            "account_* is everything on the Akash account, including other tools"
        ),
    }


def _median(values: list[float]) -> float:
    return round(statistics.median(values), 3) if values else 0.0


def provider_stats(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by.setdefault(str(row.get("provider") or "?"), []).append(row)

    out: list[dict[str, Any]] = []
    for provider, items in by.items():
        ready = [i for i in items if not i.get("start_failed")]
        failed = [i for i in items if i.get("start_failed")]
        hours = sum(
            max(0.0, float(i.get("closed") or 0) - float(i.get("created") or 0)) / 3600
            for i in items
            if i.get("closed")
        )
        usd = sum(float(i.get("est_cost_usd") or 0) for i in items)
        restarts = sum(int(i.get("restarts") or 0) for i in items)
        out.append(
            {
                "provider": provider,
                "boxes": len(items),
                "started": len(ready),
                "start_failed": len(failed),
                "start_rate": round(len(ready) / len(items), 3) if items else 0.0,
                "ready_s_median": _median([float(i.get("ready_after_s") or 0) for i in ready]),
                "restarts": restarts,
                "restart_per_hour": round(restarts / hours, 3) if hours else 0.0,
                "gpu": ",".join(sorted({str(i.get("gpu")) for i in items if i.get("gpu")})),
                "usd_hr_median": _median([float(i.get("usd_hr") or 0) for i in items]),
                "real_usd_hr": round(usd / hours, 4) if hours else 0.0,
                "total_usd": round(usd, 4),
            }
        )
    out.sort(
        key=lambda r: (r["start_rate"], -r["restart_per_hour"], r["real_usd_hr"]),
        reverse=True,
    )
    return out
