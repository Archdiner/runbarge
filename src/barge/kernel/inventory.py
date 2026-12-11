from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any

from .accounting import Rates, worst_case_spend
from .ids import Dseq, RunId
from .records import RunRecord
from .state import BoxPhase
from .tags import Owner, Tag

CHAIN_CLOSED = "closed"
CHAIN_MISSING = "missing"
CHAIN_UNKNOWN = "unknown"

OWNER_LABELS: Mapping[Owner, str] = {
    Owner.THIS_INSTALL: "this barge install, no local record",
    Owner.OTHER_INSTALL: "another barge install",
    Owner.BARGE_UNKNOWN: "barge, owner unknown",
    Owner.NOT_BARGE: "not barge",
}


@dataclass(frozen=True)
class Row:
    name: str
    dseq: str
    phase: str
    owner: str
    chain: str
    gpu: str = ""
    usd_hr: float = 0.0
    spent_usd: float = 0.0
    age_s: float = 0.0
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def local_rows(
    records: list[RunRecord],
    chain: Mapping[Dseq, str],
    starting: Mapping[RunId, bool],
    rates: Rates,
    now: float,
) -> list[Row]:
    rows = []
    for record in records:
        if record.kind != "box" or record.ended is not None:
            continue
        cur = record.current
        phase = cur.phase.value if cur is not None else "intent"
        which = cur.dseq if cur is not None and cur.dseq else ""
        seen = chain.get(Dseq(which), CHAIN_UNKNOWN) if which else CHAIN_UNKNOWN
        note = ""
        if seen == CHAIN_CLOSED:
            note = "Akash says closed; `barge gc --yes` frees the name"
        elif cur is not None and cur.phase is BoxPhase.CLOSE_UNCONFIRMED:
            note = "close not confirmed; it may still bill"
        elif (
            not starting.get(record.run)
            and not which
            and all(
                a.dseq is None
                and a.phase in (BoxPhase.INTENT, BoxPhase.CREATING, BoxPhase.CREATE_UNKNOWN)
                for a in record.attempts
                if not a.terminal
            )
        ):
            note = "interrupted start; `barge gc --yes` prunes it"
        if cur is not None and cur.phase is BoxPhase.READY:
            owner = "this machine"
        elif starting.get(record.run):
            owner = f"this machine, pid {record.owner.pid} starting it"
        else:
            owner = "this machine, starting process is gone"
        rows.append(
            Row(
                name=record.name,
                dseq=which,
                phase=phase,
                owner=owner,
                chain=seen,
                gpu=(cur.gpu if cur is not None and cur.gpu else record.spec.gpu_label),
                usd_hr=round(rates.usd_hr(cur.uact), 6) if cur is not None else 0.0,
                spent_usd=round(worst_case_spend(record.cost(), rates, now), 6),
                age_s=round(now - record.created),
                note=note,
            )
        )
    return rows


def foreign_rows(active: Mapping[Dseq, Tag], ours: set[Dseq]) -> list[Row]:
    return [
        Row(name="", dseq=which, phase="active", owner=OWNER_LABELS[tag.owner], chain="active")
        for which, tag in sorted(active.items())
        if which not in ours
    ]
