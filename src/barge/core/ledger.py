from __future__ import annotations

import json
import os
import statistics
import time
from pathlib import Path


def append(path: Path, entry: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, sort_keys=True) + "\n")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def read(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows = []
    with open(path) as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows


def today_usd(path: Path) -> float:
    today = time.strftime("%Y-%m-%d", time.gmtime())
    return sum(
        float(r.get("est_cost_usd") or 0)
        for r in read(path)
        if time.strftime("%Y-%m-%d", time.gmtime(float(r.get("created") or 0))) == today
    )


def _day(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ts))


def spend_summary(
    rows: list[dict],
    open_boxes: list[dict],
    now: float,
    actual: dict[str, float] | None = None,
    account_days: dict[str, float] | None = None,
) -> dict:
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
    live = []
    for data in open_boxes:
        start = float(data.get("leased_at") or data.get("created") or now)
        usd_hr = float(data.get("usd_hr") or 0)
        live.append(
            {
                "box": data.get("name"),
                "phase": data.get("phase") or ("open" if data.get("url") else "creating"),
                "usd_hr": usd_hr,
                "so_far_usd": round(usd_hr * max(0.0, now - start) / 3600, 4),
            }
        )

    def total(selected: list[dict]) -> float:
        return round(
            sum(i["actual_usd"] if i["actual_usd"] is not None else i["est_usd"] for i in selected),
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


def provider_stats(rows: list[dict]) -> list[dict]:
    by: dict[str, list[dict]] = {}
    for row in rows:
        by.setdefault(str(row.get("provider") or "?"), []).append(row)

    out = []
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
