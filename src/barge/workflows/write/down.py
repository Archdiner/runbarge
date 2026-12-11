from __future__ import annotations

from typing import Any

from ...akash.ops import DefinitiveError, retry
from ...kernel.budget import ExecutionBudget
from ...kernel.ids import BoxName
from ...kernel.outcome import CloseUnconfirmed, DeadlineExceeded, Outcome, ok
from ...kernel.records import CancelInfo, RunRecord
from ...kernel.state import BoxEvent, BoxPhase
from ...store.liveness import owner_running, this_owner
from ..attach import find
from ..env import WriteEnv
from ..views import receipt
from .lifecycle import apply, close_verified, finish_run, reconcile

STARTER_WAIT_S = 180.0


def _funding(env: WriteEnv, budget: ExecutionBudget) -> str:
    try:
        return retry(env.console().funding(), budget.within(15))
    except (DeadlineExceeded, DefinitiveError):
        return "unknown"


def _accounting(env: WriteEnv, budget: ExecutionBudget) -> dict[str, Any]:
    try:
        active_list = retry(env.console().active(), budget.within(30))
    except (DeadlineExceeded, DefinitiveError):
        active_list = None
    reader = env.reader()
    try:
        live_boxes = [r for r in reader.live_runs() if r.kind == "box"]
    finally:
        reader.close()
    if active_list is None:
        return {"account_active": None, "ours_open": len(live_boxes), "ours_unconfirmed": 0}
    active_dseqs = {item.dseq for item in active_list}
    expected_dseqs = {
        a.dseq for r in live_boxes for a in r.attempts if a.dseq is not None and not a.terminal
    }
    matched_ours = sum(1 for d in active_dseqs if d in expected_dseqs)
    return {
        "account_active": len(active_list),
        "ours_open": matched_ours,
        "ours_unconfirmed": len(expected_dseqs) - matched_ours,
    }


def _fresh(env: WriteEnv, record: RunRecord) -> RunRecord:
    reader = env.reader()
    try:
        found = reader.run(record.run)
    finally:
        reader.close()
    assert found is not None
    return found


def close_box(
    env: WriteEnv, record: RunRecord, budget: ExecutionBudget, by: str, outputs: list[str]
) -> Outcome:
    owner = this_owner()
    with env.writer().write_tx() as tx:
        tx.request_cancel(record.run, CancelInfo(owner.pid, owner.host, env.clock.now(), by))
    record = _fresh(env, record)
    detail = ""
    cur = record.current
    if cur is None and owner_running(env.root, record.run):
        wait = budget.within(STARTER_WAIT_S)
        while owner_running(env.root, record.run) and not wait.expired():
            wait.sleep(env.settings.poll_s)
        record = _fresh(env, record)
        cur = record.current
    if cur is not None and not cur.terminal:
        if cur.phase in (BoxPhase.INTENT, BoxPhase.CREATING, BoxPhase.CREATE_UNKNOWN):
            apply(env, record.run, cur.epoch, BoxEvent.CANCEL)
            wait = budget.within(STARTER_WAIT_S)
            while owner_running(env.root, record.run) and not wait.expired():
                wait.sleep(env.settings.poll_s)
            record = _fresh(env, record)
            cur = record.current
            if cur is not None and not cur.terminal and not owner_running(env.root, record.run):
                reconcile(env, budget.within(300), apply_changes=True)
                record = _fresh(env, record)
                cur = record.current
            if cur is not None and not cur.terminal and cur.dseq is not None:
                result = close_verified(env, record.run, cur.epoch, budget, BoxEvent.CANCEL)
                detail = result.detail
        else:
            result = close_verified(env, record.run, cur.epoch, budget, BoxEvent.CANCEL)
            detail = result.detail
    finish_run(env, record.run, f"closed by {by}")
    record = _fresh(env, record)
    rates = env.rates()
    data = receipt(record, rates, env.clock.now(), _funding(env, budget), outputs)
    data.update(_accounting(env, budget))
    data["closed"] = record.ended is not None
    if record.ended is None:
        phase = record.current.phase.value if record.current else "intent"
        raise CloseUnconfirmed(
            detail or f"box {record.name} is {phase}; its close is not confirmed and it may bill",
            [f"barge down {record.name}", "barge ls", "barge gc --yes"],
            data,
        )
    return ok(data, f"closed {record.name}")


def down(env: WriteEnv, name: BoxName, budget: ExecutionBudget) -> Outcome:
    record = find(env, name)
    if record.ended is not None:
        return ok({"box": name, "closed": True, "already": True}, f"{name} is already closed")
    return close_box(env, record, budget, "down", [])
