from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ...akash.ops import TransientError
from ...kernel.budget import ExecutionBudget
from ...kernel.ids import BoxName, JobName, RelRemotePath, rel_remote_dir, rel_remote_path
from ...kernel.outcome import BoxUnreachable, InvalidInput, Kind, NotFound, Outcome, ok
from ...kernel.state import BoxPhase
from ...remote.client import AgentError, BoxClient, ProviderUnreachable
from ..attach import attach
from ..env import ReadEnv

LS_LIMIT = 10000
LOG_STREAM_CHUNK = 256 * 1024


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


def logs(
    env: ReadEnv, name: BoxName, which: JobName, tail: int, budget: ExecutionBudget
) -> Outcome:
    try:
        found = job(env, name, which, tail, budget)
        return ok({"log": found.data.get("log", ""), "cached": False})
    except (NotFound, BoxUnreachable):
        cached = env.root / "logs" / f"{name}-{which}.log"
        if not cached.is_file():
            raise
        raw = cached.read_bytes()
        if tail > 0 and len(raw) > tail:
            raw = raw[-tail:]
        return ok(
            {
                "log": raw.decode("utf-8", "replace"),
                "cached": True,
                "log_path": str(cached),
            }
        )


def _drain_log(
    client: BoxClient,
    log_rel: RelRemotePath,
    offset: int,
    emit: Callable[[str], None],
    budget: ExecutionBudget,
) -> int:
    stat = client.stat(log_rel, budget.within(60))
    if stat is None or bool(stat.get("isdir")):
        return offset
    size = int(stat.get("size") or 0)
    if size < offset:
        offset = 0
    while offset < size:
        chunk_len = min(LOG_STREAM_CHUNK, size - offset)
        raw = client.read_bytes(log_rel, offset, chunk_len, budget.within(60))
        if not raw:
            break
        emit(raw.decode("utf-8", "replace"))
        offset += len(raw)
    return offset


def logs_follow(
    env: ReadEnv,
    name: BoxName,
    which: JobName,
    tail: int,
    every: float,
    emit: Callable[[str], None],
    budget: ExecutionBudget,
) -> Outcome:
    if every <= 0:
        raise InvalidInput("--every must be positive")
    box = attach(env, name)
    log_rel = rel_remote_path(f"jobs/{which}.log")
    try:
        info = box.client.job(which, budget.within(60), tail=0)
    except ProviderUnreachable as exc:
        raise BoxUnreachable(
            f"box {name} did not answer: {exc}", [f"barge status {name}"]
        ) from None
    if info is None:
        raise NotFound(f"no job {which} on {name}", [f"barge jobs {name}"])
    offset = 0
    try:
        initial = box.client.stat(log_rel, budget.within(60))
    except ProviderUnreachable as exc:
        raise BoxUnreachable(
            f"box {name} did not answer: {exc}", [f"barge status {name}"]
        ) from None
    if initial is not None and not bool(initial.get("isdir")) and tail > 0:
        offset = max(0, int(initial.get("size") or 0) - tail)

    while True:
        try:
            offset = _drain_log(box.client, log_rel, offset, emit, budget)
            info = box.client.job(which, budget.within(60), tail=0)
        except ProviderUnreachable as exc:
            raise BoxUnreachable(
                f"box {name} did not answer: {exc}", [f"barge status {name}"]
            ) from None
        if info is None:
            raise NotFound(f"no job {which} on {name}", [f"barge jobs {name}"])
        state = str(info.get("state") or "")
        if state != "running":
            try:
                _drain_log(box.client, log_rel, offset, emit, budget)
            except ProviderUnreachable:
                pass
            return ok({"log": "", "followed": True, "state": state, "exit": info.get("exit")})
        if budget.expired():
            return ok({"log": "", "followed": True, "state": state, "exit": info.get("exit")})
        budget.sleep(min(every, 5.0))
