from __future__ import annotations

from typing import Any

from ...akash.ops import TransientError
from ...kernel.budget import ExecutionBudget
from ...kernel.ids import BoxName, JobName, rel_remote_dir
from ...kernel.outcome import BoxUnreachable, Kind, NotFound, Outcome, ok
from ...kernel.state import BoxPhase
from ...remote.client import AgentError, ProviderUnreachable
from ..attach import attach
from ..env import ReadEnv

LS_LIMIT = 10000


def files(env: ReadEnv, name: BoxName, path: str, budget: ExecutionBudget) -> Outcome:
    box = attach(env, name)
    rel = rel_remote_dir(path)
    if rel and box.client.stat(rel, budget) is None:
        raise NotFound(f"{path} is not on {name}", [f"barge files {name}"])
    listing = box.client.listing(rel, budget, LS_LIMIT)
    data = {
        "box": name,
        "path": rel or "/w",
        "entries": [{"path": p, "size": s} for p, s in listing.entries],
        "total": listing.total,
        "truncated": listing.truncated,
    }
    if listing.truncated:
        return ok(data, f"showing {len(listing.entries)} of {listing.total} files")
    return ok(data)


def jobs(env: ReadEnv, name: BoxName | None, budget: ExecutionBudget) -> Outcome:
    reader = env.reader()
    try:
        records = [r for r in reader.live_runs() if r.kind == "box"]
    finally:
        reader.close()
    if name is not None:
        records = [r for r in records if r.name == name]
        if not records:
            raise NotFound(f"no open box named {name}", ["barge ls"])
    found: dict[str, Any] = {}
    unreachable: list[dict[str, str]] = []
    starting: list[str] = []
    for record in records:
        cur = record.current
        if cur is None or cur.phase is not BoxPhase.READY:
            starting.append(record.name)
            continue
        client = env.box(cur.url, cur.token)
        try:
            found[record.name] = client.jobs(budget.within(60))
        except (ProviderUnreachable, TransientError, AgentError) as exc:
            unreachable.append({"box": record.name, "reason": str(exc)})
    data = {"jobs": found, "unreachable_boxes": unreachable, "starting_boxes": starting}
    if unreachable:
        return Outcome(
            Kind.PARTIAL_INVENTORY,
            data,
            f"{len(unreachable)} box(es) did not answer, so their jobs are not listed",
            tuple(f"barge status {u['box']}" for u in unreachable),
        )
    return ok(data)


def job(env: ReadEnv, name: BoxName, which: JobName, tail: int, budget: ExecutionBudget) -> Outcome:
    box = attach(env, name)
    try:
        info = box.client.job(which, budget, tail=tail)
    except ProviderUnreachable as exc:
        raise BoxUnreachable(
            f"box {name} did not answer: {exc}", [f"barge status {name}"]
        ) from None
    if info is None:
        raise NotFound(f"no job {which} on {name}", [f"barge jobs {name}"])
    return ok(info)
