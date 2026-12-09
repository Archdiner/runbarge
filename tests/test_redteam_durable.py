"""Regression tests for the Red-Team Round 1 durable defects.

Covers A-2, A-7, B-1, B-3, B-4, B-8 and B-9.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from fakes import Box, Provider, world

import barge.workflows.write.durable as durable_module
import barge.workflows.write.up as up_module
from barge.akash.transport import RequestsTransport
from barge.kernel.ids import BoxName, RunId, box_name, rel_remote_path, run_id, run_token
from barge.kernel.outcome import (
    Cancelled,
    CloseUnconfirmed,
    DeadlineExceeded,
    DownloadFailed,
    Kind,
    StartFailed,
)
from barge.kernel.records import RunRecord
from barge.kernel.spec import BoxSpec
from barge.kernel.state import BoxPhase
from barge.remote.client import AgentError, BoxClient
from barge.store.liveness import this_owner
from barge.workflows.read import boxes as read_boxes
from barge.workflows.write.down import down
from barge.workflows.write.durable import CheckpointTracker, run_durable

pytestmark = pytest.mark.timeout(120)


@pytest.fixture(autouse=True)
def _enable_experimental(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BARGE_EXPERIMENTAL", "1")


IMG = "pytorch/pytorch:2.5.1-cuda12.4-cudnn9-runtime"

GPU = BoxSpec(
    gpu_models=("rtx4090",),
    gpus=1,
    cpu=4,
    mem="16Gi",
    disk="20Gi",
    hours=1.0,
    max_usd_hr=1.0,
    image=IMG,
)

# 0.049 USD at 0.05 USD/h gives 0.98h -> Akash runtimeLimitHours=1 (3600s),
# while logical hours=2.0 (7200s). With a provider at 80 uact/block ($0.048/h),
# spend freezes at $0.048 < $0.049 at the 1h runtime_deadline while the 2h
# logical deadline has not fired yet, so only the runtime deadline check ends it.
FROZEN_SPEND_SPEC = BoxSpec(
    gpu_models=("rtx4090",),
    gpus=1,
    cpu=4,
    mem="16Gi",
    disk="20Gi",
    hours=2.0,
    max_usd_hr=0.05,
    budget_usd=0.049,
    image=IMG,
)

# 820 uact/block at 6s/block is 0.492 USD/h. With a 0.80 budget epoch 0 can
# leave an unconfirmed close and still leave room for one failover epoch.
UNCONFIRMED_SPEC = BoxSpec(
    gpu_models=("rtx4090",),
    gpus=1,
    cpu=4,
    mem="16Gi",
    disk="20Gi",
    hours=1.0,
    max_usd_hr=0.50,
    budget_usd=0.80,
    image=IMG,
)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _all_runs(w: Any) -> list[RunRecord]:
    reader = w.env.reader()
    try:
        return reader.runs_since(0.0)
    finally:
        reader.close()


def _live_runs(w: Any) -> list[RunRecord]:
    reader = w.env.reader()
    try:
        return reader.live_runs()
    finally:
        reader.close()


def _seed_live_run(w: Any, name: BoxName) -> RunRecord:
    record = RunRecord(
        run=run_id(w.env.installation, run_token(secrets.token_hex(8))),
        name=name,
        kind="box",
        spec=GPU,
        created=w.clock.now() - 60.0,
        deadline=w.clock.now() + 3600.0,
        owner=this_owner(),
        note="seeded live box for a name collision",
    )
    with w.env.writer().write_tx() as tx:
        tx.create_run(record)
    return record


def _assert_clean(w: Any) -> None:
    assert w.akash.active() == []
    assert _live_runs(w) == []
    canary = read_boxes.canary(w.env, w.env.budget(60))
    assert canary.data["ours"] == 0


def _write_manifest(
    ckpt_dir: Path,
    epoch: int,
    step: int,
    payload: bytes,
    *,
    run_id_value: str | None = None,
    include_size: bool = False,
    size_override: int | None = None,
) -> str:
    ckpt_dir.mkdir(parents=True, exist_ok=True)
    (ckpt_dir / "weights.bin").write_bytes(payload)
    digest = _sha(payload)
    if include_size:
        entry: Any = {
            "rel_path": "weights.bin",
            "size": len(payload) if size_override is None else size_override,
            "sha256": digest,
        }
        files: Any = [entry]
    else:
        files = {"weights.bin": digest}
    manifest: dict[str, Any] = {"step": step, "epoch": epoch, "files": files}
    if run_id_value is not None:
        manifest["run_id"] = run_id_value
    (ckpt_dir / "manifest.json").write_text(json.dumps(manifest))
    return digest


def _script(bodies: Sequence[str]) -> str:
    return f"{sys.executable} -c '{''.join(bodies)}'"


def test_runtime_deadline_halts_run_whose_spend_is_frozen() -> None:
    """A-2: a run past attempt.runtime_deadline must stop even when spend freezes below budget."""
    with world() as w:
        w.akash.providers = [Provider("akash1provideraaaaaaaa", uact=80.0)]
        script = _script(["import time; time.sleep(30)"])
        events: list[tuple[str, dict[str, Any]]] = []
        with pytest.raises(DeadlineExceeded) as ctx:
            run_durable(
                w.env,
                box_name("frozen-deadline"),
                FROZEN_SPEND_SPEC,
                script,
                ckpt_local_dir=w.root / "ckpts",
                max_epochs=1,
                sync_every_s=30.0,
                unreachable_min=0.5,
                budget=w.env.budget(4500),
                on_event=lambda kind, payload: events.append((kind, payload)),
            )
        assert "runtime limit" in ctx.value.message
        assert "budget_halted" not in [kind for kind, _ in events]
        _assert_clean(w)


def test_child_box_name_collision_gets_a_unique_suffix(monkeypatch: pytest.MonkeyPatch) -> None:
    """A-7/B-4: a live <base>-eN forces a suffixed name and every claimed lease is released."""
    with world() as w:
        w.akash.providers = [
            Provider("akash1provideraaaaaaaa", uact=820.0),
            Provider("akash1providerbbbbbbbb", uact=820.0),
        ]
        seeded = _seed_live_run(w, box_name("collide-e1"))

        held: list[RunId] = []
        real_hold = durable_module.hold
        # The seed stays live on purpose, so it is excluded from the final check.

        def spy_hold(root: Path, rid: RunId) -> Any:
            held.append(rid)
            return real_hold(root, rid)

        # Simulate the live_box pre-check losing a race so create_run raises NameTaken.
        monkeypatch.setattr(durable_module, "hold", spy_hold)
        monkeypatch.setattr(durable_module, "_name_is_live", lambda env, name: False)

        killed = False

        def on_event(kind: str, payload: dict[str, Any]) -> None:
            nonlocal killed
            if kind == "checkpoint" and payload.get("epoch") == 0 and payload.get("step") == 1:
                if killed:
                    return
                killed = True
                w.akash.faults.close_stuck = True
                dep = w.akash.active()[0]
                assert dep.box is not None
                dep.box.stop()
                dep.box.kill_jobs()
            if kind == "failover":
                w.akash.faults.close_stuck = False

        script = _script(
            [
                "import hashlib, json, os, pathlib, time\n",
                'ckpt = pathlib.Path(os.environ["BARGE_CKPT"])\n',
                "ckpt.mkdir(parents=True, exist_ok=True)\n",
                'epoch = int(os.environ["BARGE_EPOCH"])\n',
                'mp = ckpt / "manifest.json"\n',
                "if epoch == 0:\n",
                '    payload = b"epoch-zero"\n',
                '    (ckpt / "weights.bin").write_bytes(payload)\n',
                "    sha = hashlib.sha256(payload).hexdigest()\n",
                '    (ckpt / "manifest.json").write_text(json.dumps({"step": 1, "epoch": epoch,'
                ' "files": {"weights.bin": sha}}))\n',
                "    time.sleep(60)\n",
                "else:\n",
                "    data = json.loads(mp.read_text())\n",
                '    assert data["step"] == 1\n',
                '    assert (ckpt / "weights.bin").read_bytes() == b"epoch-zero"\n',
                '    pathlib.Path("out").mkdir(exist_ok=True)\n',
                '    pathlib.Path("out/result.txt").write_text("restored")\n',
            ]
        )
        out_file = w.root / "result.txt"
        res = run_durable(
            w.env,
            box_name("collide"),
            UNCONFIRMED_SPEC,
            script,
            gets=[f"out/result.txt:{out_file}"],
            ckpt_local_dir=w.root / "ckpts",
            max_epochs=3,
            sync_every_s=0.2,
            unreachable_min=0.2,
            budget=w.env.budget(600),
            on_event=on_event,
        )

        assert res.kind is Kind.OK
        assert res.data["epochs"] == 2
        assert res.data["failovers"] == 1
        assert out_file.read_text() == "restored"

        runs = _all_runs(w)
        child_names = [r.name for r in runs if r.name.startswith("collide-e1-")]
        assert len(child_names) == 1
        assert child_names[0] != "collide-e1"

        reader = w.env.reader()
        try:
            still_live = reader.run(seeded.run)
        finally:
            reader.close()
        assert still_live is not None and still_live.ended is None

        # Every hold, including the one released after the NameTaken collision,
        # must be free once the run has finished.
        assert len(held) >= 3
        for rid in held:
            lease = real_hold(w.env.root, rid)
            assert lease is not None
            lease.release()
        # Epoch 0 kept an unconfirmed close, so that one deployment is left for gc.
        assert len(w.akash.active()) == 1
        live_names = sorted(r.name for r in _live_runs(w))
        assert live_names == ["collide", "collide-e1"]


def test_post_success_close_unconfirmed_never_fails_over() -> None:
    """B-1: a successful job with an unconfirmed close halts instead of re-running."""
    with world() as w:
        events: list[tuple[str, dict[str, Any]]] = []
        made_unconfirmed = False

        def on_event(kind: str, payload: dict[str, Any]) -> None:
            nonlocal made_unconfirmed
            events.append((kind, payload))
            if kind == "checkpoint" and payload.get("step") == 1:
                made_unconfirmed = True
                w.akash.faults.close_stuck = True

        script = _script(
            [
                "import hashlib, json, os, pathlib\n",
                'ckpt = pathlib.Path(os.environ["BARGE_CKPT"])\n',
                "ckpt.mkdir(parents=True, exist_ok=True)\n",
                'epoch = int(os.environ["BARGE_EPOCH"])\n',
                'payload = b"done"\n',
                '(ckpt / "weights.bin").write_bytes(payload)\n',
                'pathlib.Path("out").mkdir(exist_ok=True)\n',
                'pathlib.Path("out/result.txt").write_text("completed")\n',
                "sha = hashlib.sha256(payload).hexdigest()\n",
                '(ckpt / "manifest.json").write_text(json.dumps({"step": 1, "epoch": epoch,'
                ' "files": {"weights.bin": sha}}))\n',
            ]
        )
        out_file = w.root / "result.txt"
        with pytest.raises(CloseUnconfirmed) as ctx:
            run_durable(
                w.env,
                box_name("post-success"),
                GPU,
                script,
                gets=[f"out/result.txt:{out_file}"],
                ckpt_local_dir=w.root / "ckpts",
                max_epochs=3,
                sync_every_s=0.2,
                unreachable_min=0.3,
                budget=w.env.budget(600),
                on_event=on_event,
            )

        assert made_unconfirmed
        assert ctx.value.kind is Kind.CLOSE_UNCONFIRMED
        assert ctx.value.data["epochs"] == 1
        assert "failover" not in [kind for kind, _ in events]
        assert "completed" not in [kind for kind, _ in events]
        # The job ran exactly once and the still-open box was never replaced.
        assert len(w.akash.deployments) == 1
        assert out_file.read_text() == "completed"

        reader = w.env.reader()
        try:
            runs = reader.runs_since(0.0)
        finally:
            reader.close()
        assert [r.name for r in runs] == ["post-success"]
        assert runs[0].current is not None
        assert runs[0].current.phase is BoxPhase.CLOSE_UNCONFIRMED


@pytest.mark.parametrize(
    "error",
    [AgentError(500, "boom"), RuntimeError("boom")],
    ids=["agent-error", "unexpected-base-exception"],
)
def test_unexpected_error_closes_the_open_attempt(
    monkeypatch: pytest.MonkeyPatch, error: BaseException
) -> None:
    """B-3: an uncaught error while a box is open must close it and finish the run."""

    def boom(*args: Any, **kwargs: Any) -> None:
        raise error

    with world() as w:
        monkeypatch.setattr(durable_module, "submit", boom)
        with pytest.raises(type(error)):
            run_durable(
                w.env,
                box_name("unexpected"),
                GPU,
                "true",
                ckpt_local_dir=w.root / "ckpts",
                max_epochs=1,
                sync_every_s=0.2,
                unreachable_min=0.3,
                budget=w.env.budget(600),
            )
        _assert_clean(w)


def test_liveness_lock_is_held_before_the_run_record_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B-4: hold() must run before create_run so no other process sees an unlocked run."""
    with world() as w:
        seen: list[bool] = []
        real_hold = durable_module.hold

        def spy_hold(root: Path, rid: RunId) -> Any:
            reader = w.env.reader()
            try:
                exists = reader.run(rid) is not None
            finally:
                reader.close()
            seen.append(exists)
            return real_hold(root, rid)

        monkeypatch.setattr(durable_module, "hold", spy_hold)
        res = run_durable(
            w.env,
            box_name("lock-order"),
            GPU,
            _script(["print(1)"]),
            ckpt_local_dir=w.root / "ckpts",
            max_epochs=1,
            sync_every_s=0.2,
            unreachable_min=0.3,
            budget=w.env.budget(600),
        )
        assert res.kind is Kind.OK
        assert seen
        assert not any(seen)


def test_create_unknown_halts_without_failing_over(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B-8: an ambiguous create must not abandon the name and rent a second box."""
    with world() as w:
        w.akash.faults.post_ambiguous = True
        events: list[tuple[str, dict[str, Any]]] = []
        monkeypatch.setattr(up_module, "_find_by_tag", lambda starter, known: None)

        with pytest.raises(StartFailed) as ctx:
            run_durable(
                w.env,
                box_name("unknown-create"),
                GPU,
                "true",
                ckpt_local_dir=w.root / "ckpts",
                max_epochs=3,
                sync_every_s=0.2,
                unreachable_min=0.3,
                budget=w.env.budget(600),
                on_event=lambda kind, payload: events.append((kind, payload)),
            )
        assert "never confirmed" in ctx.value.message
        assert "fail over" in ctx.value.message
        assert "failover" not in [kind for kind, _ in events]
        assert len(w.akash.deployments) == 1

        runs = _all_runs(w)
        assert [r.name for r in runs] == ["unknown-create"]
        current = runs[0].current
        assert current is not None and current.phase is BoxPhase.CREATE_UNKNOWN


def test_down_on_root_name_cancels_the_failover_child() -> None:
    """B-8: barge down <name> must cancel an active <name>-eN failover child."""
    with world() as w:
        w.akash.providers = [
            Provider("akash1provideraaaaaaaa", uact=820.0),
            Provider("akash1providerbbbbbbbb", uact=820.0),
        ]
        stopped_epoch_zero = False
        cancelled_child = False

        def on_event(kind: str, payload: dict[str, Any]) -> None:
            nonlocal stopped_epoch_zero, cancelled_child
            if (
                kind == "checkpoint"
                and payload.get("epoch") == 0
                and payload.get("step") == 1
                and not stopped_epoch_zero
            ):
                stopped_epoch_zero = True
                w.akash.faults.close_stuck = True
                dep = w.akash.active()[0]
                assert dep.box is not None
                dep.box.stop()
                dep.box.kill_jobs()
                return
            if (
                kind == "checkpoint"
                and payload.get("epoch") == 1
                and payload.get("step") == 2
                and not cancelled_child
            ):
                cancelled_child = True
                w.akash.faults.close_stuck = False
                down(w.env, box_name("cancel-root"), w.env.budget(120))

        script = _script(
            [
                "import hashlib, json, os, pathlib, time\n",
                'ckpt = pathlib.Path(os.environ["BARGE_CKPT"])\n',
                "ckpt.mkdir(parents=True, exist_ok=True)\n",
                'epoch = int(os.environ["BARGE_EPOCH"])\n',
                'mp = ckpt / "manifest.json"\n',
                "if epoch == 0:\n",
                '    payload = b"epoch-zero"\n',
                '    (ckpt / "weights.bin").write_bytes(payload)\n',
                "    sha = hashlib.sha256(payload).hexdigest()\n",
                '    (ckpt / "manifest.json").write_text(json.dumps({"step": 1, "epoch": epoch,'
                ' "files": {"weights.bin": sha}}))\n',
                "    time.sleep(60)\n",
                "else:\n",
                "    data = json.loads(mp.read_text())\n",
                '    assert data["step"] == 1\n',
                '    payload = b"epoch-one"\n',
                '    (ckpt / "weights.bin").write_bytes(payload)\n',
                "    sha = hashlib.sha256(payload).hexdigest()\n",
                '    (mp).write_text(json.dumps({"step": 2, "epoch": epoch,'
                ' "files": {"weights.bin": sha}}))\n',
                "    time.sleep(60)\n",
            ]
        )
        with pytest.raises(Cancelled):
            run_durable(
                w.env,
                box_name("cancel-root"),
                UNCONFIRMED_SPEC,
                script,
                ckpt_local_dir=w.root / "ckpts",
                max_epochs=3,
                sync_every_s=0.2,
                unreachable_min=0.2,
                budget=w.env.budget(600),
                on_event=on_event,
            )
        assert stopped_epoch_zero
        assert cancelled_child
        _assert_clean(w)


def test_checkpoint_accepts_a_higher_epoch_with_lower_steps() -> None:
    """B-9: epoch 1 step 1 must supersede epoch 0 step 10."""
    with world() as w:
        box = Box(w.root / "ckpt-w", w.root / "ckpt-rt", "tok0", "run0")
        box.start(fresh_boot=True)
        try:
            client = BoxClient(RequestsTransport(), box.url, "tok0")
            budget = w.env.budget(60)
            remote = box.root / ".barge-ckpt"
            tracker = CheckpointTracker(
                ckpt_local_dir=w.root / "ckpt-local",
                remote_ckpt_dir=rel_remote_path(".barge-ckpt"),
                active_epoch=0,
            )
            _write_manifest(remote, 0, 10, b"epoch-zero-step-ten", run_id_value="run-a")
            landed = tracker.sync_from_client(
                client, writer_epoch=0, budget=budget, expected_run_id=RunId("run-a")
            )
            assert landed == w.root / "ckpt-local" / "epoch_0" / "step_10"

            tracker.fence(1)
            _write_manifest(
                box.root / ".barge-ckpt", 1, 1, b"epoch-one-step-one", run_id_value="run-b"
            )
            landed = tracker.sync_from_client(
                client, writer_epoch=1, budget=budget, expected_run_id=RunId("run-b")
            )
            assert landed == w.root / "ckpt-local" / "epoch_1" / "step_1"
            assert tracker.latest_epoch == 1
            assert tracker.latest_step == 1
            assert tracker.latest_run_id == "run-b"
        finally:
            box.stop()
            box.kill_jobs()


def test_checkpoint_rejects_missing_epoch_mismatched_epoch_and_foreign_run() -> None:
    """B-9: the manifest epoch and run_id are enforced strictly."""
    with world() as w:
        box = Box(w.root / "strict-w", w.root / "strict-rt", "tok1", "run1")
        box.start(fresh_boot=True)
        try:
            client = BoxClient(RequestsTransport(), box.url, "tok1")
            budget = w.env.budget(60)
            remote = box.root / ".barge-ckpt"
            tracker = CheckpointTracker(
                ckpt_local_dir=w.root / "strict-local",
                remote_ckpt_dir=rel_remote_path(".barge-ckpt"),
                active_epoch=1,
            )

            remote.mkdir(parents=True, exist_ok=True)
            (remote / "weights.bin").write_bytes(b"x")
            (remote / "manifest.json").write_text(
                json.dumps({"step": 1, "files": {"weights.bin": _sha(b"x")}})
            )
            assert tracker.sync_from_client(client, writer_epoch=1, budget=budget) is None

            _write_manifest(remote, 0, 2, b"epoch-zero", run_id_value="run-a")
            assert (
                tracker.sync_from_client(
                    client, writer_epoch=1, budget=budget, expected_run_id=RunId("run-a")
                )
                is None
            )

            _write_manifest(remote, 1, 3, b"intruder", run_id_value="run-intruder")
            assert (
                tracker.sync_from_client(
                    client, writer_epoch=1, budget=budget, expected_run_id=RunId("run-b")
                )
                is None
            )

            _write_manifest(remote, 1, 4, b"accepted", run_id_value="run-b")
            landed = tracker.sync_from_client(
                client, writer_epoch=1, budget=budget, expected_run_id=RunId("run-b")
            )
            assert landed == w.root / "strict-local" / "epoch_1" / "step_4"
        finally:
            box.stop()
            box.kill_jobs()


def test_restore_verifies_size_and_sha_before_upload() -> None:
    """B-9: restore must reject a corrupted local checkpoint before touching the box."""
    with world() as w:
        box = Box(w.root / "restore-w", w.root / "restore-rt", "tok2", "run2")
        box.start(fresh_boot=True)
        try:
            client = BoxClient(RequestsTransport(), box.url, "tok2")
            budget = w.env.budget(60)
            payload = b"restore-me"
            step_dir = w.root / "restore-local" / "epoch_0" / "step_1"
            _write_manifest(
                step_dir,
                0,
                1,
                payload,
                run_id_value="run-a",
                include_size=True,
                size_override=len(payload) + 1,
            )
            tracker = CheckpointTracker(
                ckpt_local_dir=w.root / "restore-local",
                remote_ckpt_dir=rel_remote_path(".barge-ckpt"),
                active_epoch=0,
                latest_epoch=0,
                latest_step=1,
                latest_dir=step_dir,
            )

            with pytest.raises(DownloadFailed):
                tracker.restore(client, budget)
            remote_file = box.root / ".barge-ckpt" / "weights.bin"
            assert not remote_file.exists()

            _write_manifest(step_dir, 0, 1, payload, run_id_value="run-a", include_size=True)
            (step_dir / "weights.bin").write_bytes(b"corrupt!")
            with pytest.raises(DownloadFailed):
                tracker.restore(client, budget)
            assert not remote_file.exists()

            (step_dir / "weights.bin").write_bytes(payload)
            assert tracker.restore(client, budget) is True
            assert remote_file.read_bytes() == payload
        finally:
            box.stop()
            box.kill_jobs()
