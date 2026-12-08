"""Append-only run ledger and provider scores.

One JSON line per box at close. The ledger is the source of truth for the
reliability question; a single anecdote is not.
"""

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
