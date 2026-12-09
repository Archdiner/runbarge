"""Red-team Round 2 regressions for money, accounting, store, lifecycle, and fleet."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fakes import Deployment, world

from barge.akash.ops import TransientError
from barge.kernel.accounting import (
    AttemptCost,
    BlockTime,
    Rates,
    attempt_billable_end,
    attempt_spend,
    runtime_limit_hours,
)
from barge.kernel.ids import (
    RunId,
    box_name,
    install_id,
    run_id,
    run_token,
)
from barge.kernel.outcome import (
    AkashRejected,
    Cancelled,
    DeadlineExceeded,
    InvalidInput,
    Kind,
)
from barge.kernel.records import (
    AttemptRecord,
    AttemptUpdate,
    CancelInfo,
    LedgerRow,
    Owner,
    RunRecord,
)
from barge.kernel.spec import BoxSpec
from barge.kernel.state import BoxEvent, BoxPhase
from barge.kernel.tags import placement_name
from barge.store import db
from barge.store.db import DB_NAME
from barge.store.open import open_store, repair
from barge.workflows.write import durable, fleet, lifecycle, up
from barge.workflows.write.lifecycle import ledger_row

CPU = BoxSpec(gpus=0, cpu=1, mem="1Gi", disk="2Gi", hours=1, max_usd_hr=0.05)
GPU = BoxSpec(
    gpu_models=("rtx4090",), gpus=1, cpu=4, mem="16Gi", disk="20Gi", hours=1, max_usd_hr=1.0
)


def _manual_run(env: up.WriteEnv, name: str, spec: BoxSpec, token: str) -> RunRecord:
    now = env.clock.now()
    record = RunRecord(
        run=run_id(env.installation, run_token(token)),
        name=box_name(name),
        kind="box",
        spec=spec,
        created=now,
        deadline=now + spec.hours * 3600,
        owner=Owner(1, "", "host"),
    )
    with env.writer().write_tx() as tx:
        tx.create_run(record)
        tx.add_attempt(record.run, now, now + spec.hours * 3600)
    return record


def _run(env: up.WriteEnv, rid: RunId) -> RunRecord:
    reader = env.reader()
    try:
        record = reader.run(rid)
    finally:
        reader.close()
    assert record is not None
    return record


# A2-1: a close discovered hours later bills at the runtimeLimitHours ceiling.
def test_closed_attempt_spend_never_exceeds_the_runtime_ceiling() -> None:
    leased = 1_000.0
    ceiling_s = runtime_limit_hours(0.25) * 3600.0
    runtime_deadline = leased + ceiling_s
    late = AttemptCost(0, BoxPhase.CLOSED, 1000.0, leased, leased + 5 * 3600.0, runtime_deadline)
    rates = Rates(BlockTime(6.0, "test"))

    assert attempt_billable_end(late, leased + 6 * 3600.0) == runtime_deadline
    assert attempt_spend(late, rates, leased + 6 * 3600.0) == pytest.approx(
        rates.usd_hr(1000.0) * 1.0
    )


# A2-2: an active deployment whose local attempt is closed must still be closed.
def test_reconcile_closes_a_closed_but_active_deployment() -> None:
    with world() as w:
        record = up.start_box(w.env, box_name("ghost"), GPU, w.env.budget(600))
        assert record.current is not None
        dseq = record.current.dseq
        assert dseq is not None
        with w.env.writer().write_tx() as tx:
            tx.apply(record.run, 0, BoxEvent.CLOSE_REQUESTED)
            tx.apply(
                record.run,
                0,
                BoxEvent.CHAIN_CLOSED,
                AttemptUpdate(closed_at=w.clock.now()),
            )
        assert w.akash.deployments[dseq].state == "active"

        result = lifecycle.reconcile(w.env, w.env.budget(600), apply_changes=True)

        assert dseq in result.orphans
        assert dseq in result.closed
        assert w.akash.deployments[dseq].state == "closed"


# A2-2: a duplicate deployment carrying a live run tag but another dseq is closed.
def test_reconcile_closes_a_stale_duplicate_tagged_deployment() -> None:
    with world() as w:
        record = up.start_box(w.env, box_name("dup"), GPU, w.env.budget(600))
        assert record.current is not None
        live_dseq = record.current.dseq
        assert live_dseq is not None
        stale = "9900001"
        w.akash.deployments[stale] = Deployment(
            stale,
            f"profiles:\n  placement:\n    dcloud:\n      value: {placement_name(record.run)}\n",
            created=w.clock.now(),
        )
        foreign = "9900002"
        other_install = install_id("ffffffffffffffff")
        other_run = run_id(other_install, run_token("00000000000000ff"))
        w.akash.deployments[foreign] = Deployment(
            foreign,
            f"profiles:\n  placement:\n    dcloud:\n      value: {placement_name(other_run)}\n",
            created=w.clock.now(),
        )

        result = lifecycle.reconcile(w.env, w.env.budget(600), apply_changes=True)

        assert stale in result.orphans
        assert w.akash.deployments[stale].state == "closed"
        assert w.akash.deployments[live_dseq].state == "active"
        assert w.akash.deployments[foreign].state == "active"
        assert result.foreign


# A2-3: closed attempts already in the ledger are not committed a second time.
def test_daily_budget_does_not_double_count_closed_attempts() -> None:
    # Correct worst case is 0.75 spent + 0.05 ceiling = 0.80; double counting is 1.55.
    with world(budget_usd_per_day=0.851) as w:
        now = w.clock.now()
        rates = w.env.rates()
        uact = 1e6 * rates.block.seconds / 3600.0
        leased = now - 0.75 * 3600.0
        record = _manual_run(w.env, "spent", CPU, "aaaaaaaaaaaaaaaa")
        with w.env.writer().write_tx() as tx:
            tx.apply(record.run, 0, BoxEvent.POST_SENT)
            tx.apply(record.run, 0, BoxEvent.DEPLOYMENT_CREATED)
            tx.apply(
                record.run,
                0,
                BoxEvent.LEASE_CREATED,
                AttemptUpdate(uact=uact, leased_at=leased),
            )
            tx.apply(record.run, 0, BoxEvent.URI_SEEN, AttemptUpdate(url="http://127.0.0.1:8081"))
            tx.apply(record.run, 0, BoxEvent.HEALTH_OK, AttemptUpdate(ready_at=leased + 30.0))
            tx.apply(record.run, 0, BoxEvent.CLOSE_REQUESTED)
            tx.apply(
                record.run,
                0,
                BoxEvent.CHAIN_CLOSED,
                AttemptUpdate(closed_at=now),
            )
        attempt = _run(w.env, record.run).current
        assert attempt is not None
        assert attempt.phase is BoxPhase.CLOSED
        spend = attempt_spend(attempt.cost(), rates, now)
        assert spend == pytest.approx(0.75)
        with w.env.writer().write_tx() as tx:
            tx.append_ledger(
                LedgerRow(
                    record.run,
                    0,
                    {"kind": "box", "est_cost_usd": spend, "closed": now},
                ),
                now,
            )

        assert up.daily_budget_problem(w.env, CPU, False) is None


# A2-4: a migrated READY box keeps ready_at and is not recorded as a failed start.
def test_legacy_ready_box_keeps_ready_at_so_the_close_is_not_a_failed_start(
    tmp_path: Path,
) -> None:
    root = tmp_path / "state"
    boxes = root / "boxes"
    boxes.mkdir(parents=True)
    install = "0123456789abcdef"
    (root / "installation.json").write_text(json.dumps({"id": install}))
    base: dict[str, Any] = {
        "name": "ready",
        "url": "http://127.0.0.1:8081",
        "dseq": "4242",
        "provider": "akash1provideraaaaaaaa",
        "token": "tok",
        "uact": 60.0,
        "leased_at": 100.0,
        "created": 100.0,
    }
    (boxes / "ready.json").write_text(
        json.dumps(
            {
                **base,
                "run_id": f"{install}:aaaabbbbccccdddd",
                "ready_after_s": 12.5,
            }
        )
    )
    (boxes / "ready_no_timing.json").write_text(
        json.dumps(
            {
                **base,
                "name": "ready2",
                "dseq": "4243",
                "run_id": f"{install}:aaaabbbbccccddde",
            }
        )
    )

    opened = open_store(root)
    reader = opened.store.reader()
    try:
        timed = reader.live_box(box_name("ready"))
        fallback = reader.live_box(box_name("ready2"))
    finally:
        reader.close()
    assert timed is not None and timed.current is not None
    assert fallback is not None and fallback.current is not None
    assert timed.current.phase is BoxPhase.READY
    assert timed.current.ready_at == pytest.approx(112.5)
    assert fallback.current.ready_at == pytest.approx(100.0)

    row = ledger_row(timed, timed.current, Rates(BlockTime(6.0, "test")), 200.0)
    assert row.data["kind"] == "box"
    assert row.data["start_failed"] is False
    assert row.data["ready_after_s"] == pytest.approx(12.5)


# B2-1: a root stop request halts a child epoch before it rents anything.
def test_root_cancel_halts_child_provisioning() -> None:
    with world() as w:
        root = _manual_run(w.env, "root", CPU, "1111111111111111")
        with w.env.writer().write_tx() as tx:
            tx.request_cancel(root.run, CancelInfo(1, "host", w.clock.now(), "down"))
        child = _manual_run(w.env, "root-e1", CPU, "2222222222222222")
        starter = up.Starter(
            w.env,
            _run(w.env, child.run),
            w.env.rates(),
            w.env.budget(60),
            w.clock.now(),
            root_run_id=root.run,
        )

        with pytest.raises(Cancelled):
            starter.stop_check(0)
        assert w.akash.active() == []


def test_provision_epoch_forwards_the_root_run_id() -> None:
    seen: list[RunId | None] = []

    def fake_attempt(starter: up.Starter, *args: object, **kwargs: object) -> AttemptRecord:
        seen.append(starter.root_run_id)
        raise Cancelled("stopped by a stop request")

    with world() as w:
        child = _manual_run(w.env, "child", CPU, "cccccccccccccccc")
        root_rid = run_id(w.env.installation, run_token("dddddddddddddddd"))
        with patch.object(durable, "_attempt", fake_attempt), pytest.raises(Cancelled):
            durable._provision_epoch(
                w.env,
                _run(w.env, child.run),
                child.spec,
                set(),
                5.0,
                w.env.rates(),
                w.env.budget(60),
                w.clock.now(),
                root_rid,
            )
    assert seen == [root_rid]


# B2-2: a concurrent writer closing the chain during the poll window is verified.
def test_close_verified_accepts_a_concurrent_chain_close() -> None:
    with world() as w:
        record = up.start_box(w.env, box_name("timeout"), GPU, w.env.budget(600))
        assert record.current is not None
        epoch = record.current.epoch
        w.akash.faults.close_stuck = True
        real_apply = lifecycle.apply

        def collide(
            env: up.WriteEnv,
            run: RunId,
            which: int,
            event: BoxEvent,
            update: AttemptUpdate | None = None,
        ) -> Any:
            if event is BoxEvent.CLOSE_TIMEOUT:
                real_apply(
                    env,
                    run,
                    which,
                    BoxEvent.CHAIN_CLOSED,
                    AttemptUpdate(closed_at=env.clock.now()),
                )
            return real_apply(env, run, which, event, update)

        with patch.object(lifecycle, "apply", side_effect=collide):
            result = lifecycle.close_verified(
                w.env, record.run, epoch, w.env.budget(600), BoxEvent.CLOSE_REQUESTED
            )

        assert result.verified is True
        assert result.attempt.phase is BoxPhase.CLOSED


# B2-3: quote takes the liveness lock before the run row exists.
def test_quote_takes_the_lease_before_the_run_row() -> None:
    with world() as w:
        seen: list[bool] = []
        real_hold = fleet.hold

        def spy(root: Path, rid: RunId) -> Any:
            reader = w.env.reader()
            try:
                present = reader.run(rid) is not None
            finally:
                reader.close()
            seen.append(present)
            return real_hold(root, rid)

        with patch.object(fleet, "hold", side_effect=spy):
            fleet.quote(w.env, CPU, w.env.budget(600))
        assert seen == [False]


# B2-4: a transient SQLite lock is not corrupt state and must not be repaired away.
def test_a_busy_database_is_not_reported_as_corrupt_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "state"
    root.mkdir()
    opened = open_store(root)
    path = root / DB_NAME
    monkeypatch.setattr(db, "BUSY_TIMEOUT_MS", 50)
    blocker = sqlite3.connect(path, isolation_level=None, timeout=0)
    blocker.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(InvalidInput) as create_info:
            db.create_schema(path)
        assert "busy" in create_info.value.message
        assert "doctor --repair" not in create_info.value.message
        with pytest.raises(InvalidInput):
            open_store(root)
        with pytest.raises(InvalidInput):
            repair(root, None)
        assert not list(root.glob(f"{DB_NAME}.corrupt-*"))
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()

    assert open_store(root).installation == opened.installation


# D-9: a Console outage during gc is an Akash rejection, not a start failure.
@pytest.mark.parametrize(
    "outage",
    [DeadlineExceeded("console down"), TransientError(0, "connection refused")],
)
def test_gc_maps_a_console_outage_to_akash_rejected(outage: Exception) -> None:
    with (
        world() as w,
        patch.object(fleet, "reconcile", side_effect=outage),
        pytest.raises(AkashRejected) as info,
    ):
        fleet.gc(w.env, False, w.env.budget(60))
    assert "could not reach Akash Console" in info.value.message
    assert info.value.outcome().kind is Kind.AKASH_REJECTED
    assert info.value.outcome().exit_code == 13
