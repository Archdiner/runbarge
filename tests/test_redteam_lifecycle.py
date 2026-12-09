"""Red-team Round 1 regressions for money, accounting, store, and lifecycle."""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from fakes import world

from barge.kernel.accounting import AttemptCost, attempt_billable_end, runtime_limit_hours
from barge.kernel.ids import BoxName, RunId, box_name, job_name, run_id, run_token
from barge.kernel.outcome import (
    BudgetExceeded,
    Cancelled,
    CloseUnconfirmed,
    CorruptState,
    DeadlineExceeded,
    Kind,
)
from barge.kernel.records import Owner, RunRecord
from barge.kernel.spec import BoxSpec
from barge.kernel.state import BoxEvent, BoxPhase
from barge.remote.client import AgentError
from barge.store.db import NameTaken, WriteTx
from barge.store.liveness import hold, owner_running
from barge.store.open import open_store, repair
from barge.workflows.write import down as write_down
from barge.workflows.write import fleet, jobs, up
from barge.workflows.write.lifecycle import CloseResult

CPU = BoxSpec(gpus=0, cpu=1, mem="1Gi", disk="2Gi", hours=1, max_usd_hr=0.05)
GPU = BoxSpec(
    gpu_models=("rtx4090",), gpus=1, cpu=4, mem="16Gi", disk="20Gi", hours=1, max_usd_hr=1.0
)
LEGACY_ID = "1234567890abcdef"


def _record(env: up.WriteEnv, name: str) -> RunRecord:
    reader = env.reader()
    try:
        found = reader.latest_box(box_name(name))
    finally:
        reader.close()
    assert found is not None
    return found


def _live(env: up.WriteEnv, name: str) -> RunRecord | None:
    reader = env.reader()
    try:
        return reader.live_box(box_name(name))
    finally:
        reader.close()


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


# A-1 / A2-1: the billable end is the observed close, clamped to the Akash hour ceiling.
def test_closed_attempt_clamps_a_late_discovery_to_the_runtime_ceiling() -> None:
    leased = 1000.0
    requested_hours = 0.25
    ceiling_s = runtime_limit_hours(requested_hours) * 3600.0
    runtime_deadline = leased + ceiling_s
    assert ceiling_s == 3600.0

    observed = AttemptCost(0, BoxPhase.CLOSED, 1000.0, leased, leased + 600.0, runtime_deadline)
    assert attempt_billable_end(observed, leased + 900.0) == leased + 600.0

    late = AttemptCost(0, BoxPhase.CLOSED, 1000.0, leased, leased + 5 * 3600.0, runtime_deadline)
    assert attempt_billable_end(late, leased + 6 * 3600.0) == runtime_deadline
    assert attempt_billable_end(late, leased + 6 * 3600.0) != leased + 5 * 3600.0
    assert attempt_billable_end(late, leased + 6 * 3600.0) != leased + requested_hours * 3600.0


def test_close_unconfirmed_attempt_bills_to_the_runtime_ceiling() -> None:
    unconfirmed = AttemptCost(0, BoxPhase.CLOSE_UNCONFIRMED, 1000.0, 100.0, None, 7200.0)
    assert attempt_billable_end(unconfirmed, 300.0) == 7200.0


def test_runtime_deadline_uses_the_akash_hour_ceiling() -> None:
    spec = BoxSpec(gpu_models=("rtx4090",), gpus=1, hours=1.5, max_usd_hr=1.0)
    with world() as w:
        record = up.start_box(w.env, box_name("ceiling"), spec, w.env.budget(600))
        attempt = record.current
        assert attempt is not None
        assert attempt.runtime_deadline == pytest.approx(attempt.created + 2 * 3600.0)
        write_down.down(w.env, box_name("ceiling"), w.env.budget(600))


# A-2: a job must never sit alive past the logical deadline.
def test_watch_closes_the_box_at_its_logical_deadline() -> None:
    with world() as w:
        record = up.start_box(w.env, box_name("deadline"), GPU, w.env.budget(600))
        jobs.exec_job(
            w.env, box_name("deadline"), job_name("slow"), "sleep 5", False, w.env.budget(60)
        )
        with w.env.writer().write_tx() as tx:
            tx.conn.execute(
                "UPDATE runs SET deadline = ? WHERE run_id = ?",
                (w.clock.now() - 1.0, record.run),
            )
        with pytest.raises(DeadlineExceeded):
            jobs.wait(
                w.env,
                box_name("deadline"),
                job_name("slow"),
                [],
                False,
                0.2,
                5.0,
                w.env.budget(600),
            )
        assert w.akash.active() == []
        assert _record(w.env, "deadline").ended is not None


# A-3: unleased starting runs commit their ceiling, and the SDK path enforces it.
def test_daily_budget_counts_an_unleased_start_at_its_ceiling() -> None:
    with world(budget_usd_per_day=1.0) as w:
        _manual_run(w.env, "pending", GPU, "1234567890abcdef")
        problem = up.daily_budget_problem(w.env, CPU, False)
        assert problem is not None
        assert "daily budget" in problem


def test_start_box_enforces_the_daily_budget_without_the_cli() -> None:
    with world(budget_usd_per_day=0.5) as w:
        with pytest.raises(BudgetExceeded):
            up.start_box(w.env, box_name("budgeted"), GPU, w.env.budget(600))
        assert w.akash.deployments == {}
        assert _live(w.env, "budgeted") is None


# A-4: 0.1.10 used locks/<run>.lock with a colon.
def test_owner_running_sees_a_held_legacy_colon_lock(tmp_path: Path) -> None:
    rid = RunId(f"{LEGACY_ID}:1111222233334444")
    locks = tmp_path / "locks"
    locks.mkdir(parents=True)
    legacy = locks / f"{rid}.lock"
    legacy.write_text("")
    fd = os.open(legacy, os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        assert owner_running(tmp_path, rid) is True
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    assert owner_running(tmp_path, rid) is False


def test_owner_running_does_not_create_a_legacy_lock(tmp_path: Path) -> None:
    rid = RunId(f"{LEGACY_ID}:1111222233334444")
    assert owner_running(tmp_path, rid) is False
    assert not (tmp_path / "locks" / f"{rid}.lock").exists()


# A-5: repairing a corrupt installation id must import, never orphan, 0.1 state.
def test_repair_imports_legacy_boxes_before_setting_legacy_imported(tmp_path: Path) -> None:
    root = tmp_path / "state"
    boxes = root / "boxes"
    boxes.mkdir(parents=True)
    (root / "installation.json").write_text(json.dumps({"id": LEGACY_ID}))
    (boxes / "kept.json").write_text(
        json.dumps(
            {
                "name": "kept",
                "run_id": f"{LEGACY_ID}:aaaabbbbccccdddd",
                "dseq": "4242",
                "created": 100.0,
            }
        )
    )
    (root / "installation.id").write_text("garbage not a tag\n")

    report = repair(root, None)

    assert report["installation"] == LEGACY_ID
    assert report["source"] == "barge 0.1 file"
    opened = open_store(root)
    reader = opened.store.reader()
    try:
        found = reader.live_box(BoxName("kept"))
    finally:
        reader.close()
    assert found is not None
    assert not (root / "boxes").exists()


# A-6: a stale intent may reuse the name of a live box during the import.
def test_import_legacy_disambiguates_an_intent_reusing_a_live_box_name(
    tmp_path: Path,
) -> None:
    root = tmp_path / "state"
    boxes = root / "boxes"
    boxes.mkdir(parents=True)
    (root / "installation.json").write_text(json.dumps({"id": LEGACY_ID}))
    (boxes / "dup.json").write_text(
        json.dumps(
            {
                "name": "dup",
                "run_id": f"{LEGACY_ID}:1111111111111111",
                "dseq": "1",
                "created": 100.0,
            }
        )
    )
    intents = root / "intents"
    intents.mkdir()
    (intents / "dup-intent.json").write_text(
        json.dumps(
            {
                "name": "dup",
                "run_id": f"{LEGACY_ID}:2222222222222222",
                "dseq": "2",
                "created": 100.0,
            }
        )
    )

    opened = open_store(root)
    assert opened.imported["runs"] == 2
    reader = opened.store.reader()
    try:
        names = sorted(r.name for r in reader.live_runs() if r.kind == "box")
    finally:
        reader.close()
    assert len(names) == 2
    assert "dup" in names
    assert any(name != "dup" for name in names)


# B-2: a deadline while collecting bids must close the open deployment.
def test_deadline_while_collecting_bids_closes_the_deployment() -> None:
    def no_bids(s: up.Starter, epoch: int, which: str) -> list[object]:
        raise DeadlineExceeded("bid polling ran out of time")

    with world() as w:
        with (
            patch.object(up, "_bids", side_effect=no_bids),
            pytest.raises(DeadlineExceeded),
        ):
            up.start_box(w.env, box_name("bidtimeout"), GPU, w.env.budget(600))
        assert w.akash.active() == []
        record = _record(w.env, "bidtimeout")
        assert record.ended is not None
        assert record.current is not None
        assert record.current.phase is BoxPhase.CLOSED
        assert record.current.dseq is not None


# B-3: wait(close=True) must clean up even when watch raises an AgentError.
def test_wait_with_close_cleans_up_after_an_agent_error() -> None:
    with world() as w:
        up.start_box(w.env, box_name("agenterr"), GPU, w.env.budget(600))
        jobs.exec_job(
            w.env, box_name("agenterr"), job_name("work"), "sleep 5", False, w.env.budget(60)
        )
        with (
            patch.object(jobs, "_check_boot", side_effect=AgentError(500, "boom")),
            pytest.raises(AgentError),
        ):
            jobs.wait(
                w.env,
                box_name("agenterr"),
                job_name("work"),
                [],
                True,
                0.2,
                5.0,
                w.env.budget(600),
            )
        assert w.akash.active() == []
        assert _record(w.env, "agenterr").ended is not None


# B-4: the liveness lock must exist before the run row, and be freed on a collision.
def test_liveness_lock_is_taken_before_the_run_row_exists() -> None:
    with world() as w:
        seen: list[bool] = []
        real_hold = hold

        def spy(root: Path, rid: RunId) -> object:
            reader = w.env.reader()
            try:
                present = reader.run(rid) is not None
            finally:
                reader.close()
            seen.append(present)
            return real_hold(root, rid)

        with patch.object(up, "hold", side_effect=spy):
            up.start_box(w.env, box_name("lockorder"), GPU, w.env.budget(600))
        assert seen
        assert seen[0] is False
        write_down.down(w.env, box_name("lockorder"), w.env.budget(600))


def test_a_name_collision_releases_the_liveness_lock() -> None:
    with world() as w:
        calls: list[RunId] = []
        real_create = WriteTx.create_run

        def collide(self: WriteTx, record: RunRecord) -> None:
            calls.append(record.run)
            if len(calls) == 1:
                raise NameTaken(RunId(f"{LEGACY_ID}:aaaaaaaaaaaaaaaa"))
            real_create(self, record)

        with patch.object(WriteTx, "create_run", collide):
            up.start_box(w.env, box_name("collision"), GPU, w.env.budget(600))
        assert calls
        free = hold(w.env.root, calls[0])
        assert free is not None
        free.release()
        write_down.down(w.env, box_name("collision"), w.env.budget(600))


def test_add_attempt_refuses_an_ended_run(tmp_path: Path) -> None:
    opened = open_store(tmp_path)
    record = RunRecord(
        run=run_id(opened.installation, run_token("1234567890abcdef")),
        name=box_name("ended"),
        kind="box",
        spec=CPU,
        created=1000.0,
        deadline=4600.0,
        owner=Owner(1, "", "host"),
    )
    with opened.store.write_tx() as tx:
        tx.create_run(record)
        epoch = tx.add_attempt(record.run, 1000.0, 4600.0)
        tx.apply(record.run, epoch, BoxEvent.CANCEL)
        assert tx.end_run(record.run, 1001.0, "done")
    with pytest.raises(CorruptState), opened.store.write_tx() as tx:
        tx.add_attempt(record.run, 1002.0, 5000.0)


# B-5: quote() must release its lease before raising CloseUnconfirmed.
def test_quote_releases_the_lease_when_the_close_is_unconfirmed() -> None:
    held: dict[str, RunId] = {}
    real_hold = hold

    def spy(root: Path, rid: RunId) -> object:
        held["run"] = rid
        return real_hold(root, rid)

    def stuck(
        env: up.WriteEnv, run: RunId, epoch: int, budget: object, reason: BoxEvent
    ) -> CloseResult:
        reader = env.reader()
        try:
            record = reader.run(run)
        finally:
            reader.close()
        assert record is not None and record.current is not None
        return CloseResult(record.current, False, "still active")

    with world() as w:
        with (
            patch.object(fleet, "hold", side_effect=spy),
            patch.object(fleet, "close_verified", side_effect=stuck),
            pytest.raises(CloseUnconfirmed),
        ):
            fleet.quote(w.env, GPU, w.env.budget(600))
        rid = held["run"]
        again = real_hold(w.env.root, rid)
        assert again is not None
        again.release()


# B-6: a concurrent down during HEALTH_OK must not mark the attempt ready.
def test_concurrent_down_during_health_ok_does_not_mark_attempt_ready() -> None:
    with world() as w:
        real_apply = up.apply

        def collide(
            env: up.WriteEnv,
            run: RunId,
            epoch: int,
            event: BoxEvent,
            update: object = None,
        ) -> object:
            if event is BoxEvent.HEALTH_OK:
                real_apply(env, run, epoch, BoxEvent.CANCEL)
            return real_apply(env, run, epoch, event, update)

        with (
            patch.object(up, "apply", side_effect=collide),
            pytest.raises(Cancelled) as info,
        ):
            up.start_box(w.env, box_name("race"), GPU, w.env.budget(600))
        assert "closed while becoming ready" in str(info.value)
        record = _record(w.env, "race")
        assert record.current is not None
        assert record.current.phase is BoxPhase.CLOSING
        assert record.current.ready_at is None
        assert record.current.boot_id == ""

        closed = write_down.down(w.env, box_name("race"), w.env.budget(600))
        assert closed.kind is Kind.OK
        assert w.akash.active() == []


# B-7: the lease update must be persisted before stop_check can halt the start.
def test_lease_update_is_recorded_before_the_stop_check() -> None:
    seen: list[tuple[BoxPhase, float, float | None]] = []
    real_stop = up.Starter.stop_check

    def stop_after_lease(self: up.Starter, epoch: int) -> None:
        fresh = self.fresh()
        attempt = fresh.attempts[epoch]
        seen.append((attempt.phase, attempt.uact, attempt.leased_at))
        if attempt.phase is BoxPhase.LEASED:
            raise BudgetExceeded("halted right after the lease")
        real_stop(self, epoch)

    with world() as w:
        with (
            patch.object(up.Starter, "stop_check", stop_after_lease),
            pytest.raises(BudgetExceeded),
        ):
            up.start_box(w.env, box_name("lease0"), GPU, w.env.budget(600))
        leased = [entry for entry in seen if entry[0] is BoxPhase.LEASED]
        assert leased
        assert leased[-1][1] > 0.0
        assert leased[-1][2] is not None
        assert w.akash.active() == []
