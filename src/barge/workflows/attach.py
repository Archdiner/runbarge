from __future__ import annotations

from dataclasses import dataclass

from ..kernel.ids import BoxName
from ..kernel.outcome import BoxUnreachable, NotFound
from ..kernel.records import AttemptRecord, RunRecord
from ..remote.client import BoxClient
from .env import ReadEnv


@dataclass(frozen=True)
class Attached:
    record: RunRecord
    attempt: AttemptRecord
    client: BoxClient


def find(env: ReadEnv, name: BoxName) -> RunRecord:
    reader = env.reader()
    try:
        record = reader.latest_box(name)
    finally:
        reader.close()
    if record is None:
        raise NotFound(f"no box named {name}", ["barge ls"])
    return record


def attach(env: ReadEnv, name: BoxName) -> Attached:
    record = find(env, name)
    if record.ended is not None:
        raise NotFound(f"box {name} is closed", ["barge ls", f"barge up {name}"])
    ready = record.ready
    if ready is None:
        phase = record.current.phase.value if record.current else "intent"
        raise BoxUnreachable(
            f"box {name} is {phase}, not ready",
            [f"barge status {name}", f"barge down {name}"],
        )
    return Attached(record, ready, env.box(ready.url, ready.token))
