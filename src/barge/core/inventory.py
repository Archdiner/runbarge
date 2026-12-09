from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .tags import UNKNOWN_TAG

GONE = ("closed",)


@dataclass(frozen=True)
class Row:
    name: str
    dseq: str
    phase: str
    owner: str
    gpu: str = ""
    usd_hr: float = 0.0
    spent_usd: float = 0.0
    age_s: float = 0.0


@dataclass(frozen=True)
class Inventory:
    rows: list[Row]
    close_locally: list[str]


def inventory(
    records: list[dict[str, Any]],
    chain_state: dict[str, str],
    active_tags: dict[str, str],
    installation_id: str,
    live_runs: set[str],
    now: float,
) -> Inventory:
    rows: list[Row] = []
    close: list[str] = []
    ours: set[str] = set()
    for data in records:
        if data.get("closed"):
            continue
        name = str(data.get("name") or "")
        dseq = str(data.get("dseq") or "")
        run_id = str(data.get("run_id") or "")
        live = run_id in live_runs
        if dseq and chain_state.get(dseq) in GONE:
            if run_id and run_id in live_runs:
                phase = str(data.get("phase") or "creating")
                owner = f"this machine, pid {data.get('pid')}"
                rows.append(
                    Row(
                        name=name,
                        dseq=dseq,
                        phase=phase,
                        owner=owner,
                        gpu=str(data.get("gpu") or ""),
                        usd_hr=float(data.get("usd_hr") or 0),
                        spent_usd=0.0,
                        age_s=round(now - float(data.get("created") or now)),
                    )
                )
                ours.add(dseq)
                continue
            close.append(name)
            continue
        ours.add(dseq)
        phase = str(data.get("phase") or ("open" if data.get("url") else "creating"))
        if phase == "open":
            owner = "this machine"
        elif live:
            owner = f"this machine, pid {data.get('pid')}"
        else:
            owner = "this machine, starting process is gone"
        start = float(data.get("leased_at") or data.get("created") or now)
        usd_hr = float(data.get("usd_hr") or 0)
        rows.append(
            Row(
                name=name,
                dseq=dseq,
                phase=phase,
                owner=owner,
                gpu=str(data.get("gpu") or ""),
                usd_hr=usd_hr,
                spent_usd=round(usd_hr * max(0.0, now - start) / 3600, 4),
                age_s=round(now - float(data.get("created") or now)),
            )
        )
    for dseq, tag in sorted(active_tags.items()):
        if dseq in ours:
            continue
        if not tag:
            owner = "not barge"
        elif tag == UNKNOWN_TAG:
            owner = "barge, owner unknown"
        elif tag.startswith(f"{installation_id}:"):
            owner = "this barge install, no local record"
        else:
            owner = "another barge install"
        rows.append(Row(name="", dseq=dseq, phase="active", owner=owner))
    return Inventory(rows, close)
