from __future__ import annotations

import hashlib
import json
import sys
import unittest
import unittest.mock
from typing import Any

from fakes import Provider, world

from barge.akash.transport import RequestsTransport
from barge.kernel.accounting import AttemptCost, BlockTime, Rates, RunCost
from barge.kernel.decisions import (
    Offer,
    ProviderHistory,
    choose_offer,
    provider_history,
    provider_score,
    rank_offers,
)
from barge.kernel.failover import (
    FailureClass,
    classify_failure,
    decide_failover,
    fenced_epoch_valid,
)
from barge.kernel.ids import box_name, rel_remote_path
from barge.kernel.outcome import BudgetExceeded, JobFailed, Kind
from barge.kernel.records import LedgerRow
from barge.kernel.spec import BoxSpec
from barge.kernel.state import BoxPhase
from barge.remote.client import BoxClient
from barge.workflows.read import boxes as read_boxes
from barge.workflows.write.durable import CheckpointTracker, run_durable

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


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class FailoverKernelUnitTest(unittest.TestCase):
    def test_classify_failure_buckets(self) -> None:
        self.assertEqual(
            FailureClass.USER_CODE_FAILURE,
            classify_failure(Kind.JOB_FAILED, job_exit=7),
        )
        self.assertEqual(
            FailureClass.IMAGE_FAILURE,
            classify_failure(Kind.START_FAILED, is_boot_or_setup=True),
        )
        self.assertEqual(FailureClass.BUDGET_CAP, classify_failure(Kind.BUDGET_EXCEEDED))
        self.assertEqual(FailureClass.CANCELLED, classify_failure(Kind.CANCELLED))
        self.assertEqual(FailureClass.PROVIDER_DEATH, classify_failure(Kind.JOB_LOST))
        self.assertEqual(FailureClass.PROVIDER_DEATH, classify_failure(Kind.BOX_UNREACHABLE))
        self.assertEqual(
            FailureClass.PROVIDER_DEATH,
            classify_failure(Kind.START_FAILED, is_boot_or_setup=False),
        )

    def test_decide_failover_gates(self) -> None:
        rates = Rates(BlockTime(6.0, "test"))
        now = 1_800_000_100.0
        deadline = now + 3500.0
        run = RunCost(
            attempts=(
                AttemptCost(
                    epoch=0,
                    phase=BoxPhase.CLOSED,
                    uact_per_block=500.0,
                    leased_at=now - 60.0,
                    closed_at=now,
                    runtime_deadline=deadline,
                ),
            ),
            budget_usd=1.0,
            max_usd_hr=0.5,
        )
        ok_dec = decide_failover(
            run, rates, now, deadline, FailureClass.PROVIDER_DEATH, current_epoch=0, max_epochs=3
        )
        self.assertTrue(ok_dec.should_failover)
        self.assertEqual(1, ok_dec.next_epoch)
        self.assertIsNotNone(ok_dec.remaining_budget_usd)

        cap_dec = decide_failover(
            run, rates, now, deadline, FailureClass.PROVIDER_DEATH, current_epoch=2, max_epochs=3
        )
        self.assertFalse(cap_dec.should_failover)
        self.assertIsNone(cap_dec.next_epoch)

        user_dec = decide_failover(
            run, rates, now, deadline, FailureClass.USER_CODE_FAILURE, current_epoch=0, max_epochs=3
        )
        self.assertFalse(user_dec.should_failover)

        short_dec = decide_failover(
            run,
            rates,
            now,
            now + 60.0,
            FailureClass.PROVIDER_DEATH,
            current_epoch=0,
            max_epochs=3,
        )
        self.assertFalse(short_dec.should_failover)


class DurableFailoverTest(unittest.TestCase):
    def setUp(self) -> None:
        self._exp = unittest.mock.patch.dict("os.environ", {"BARGE_EXPERIMENTAL": "1"})
        self._exp.start()

    def tearDown(self) -> None:
        self._exp.stop()

    def test_provider_death_fails_over_and_restores_checkpoint(self) -> None:
        with world() as w:
            w.akash.providers = [
                Provider("akash1provideraaaaaaaa", uact=60.0),
                Provider("akash1providerbbbbbbbb", uact=80.0),
            ]
            events: list[tuple[str, dict[str, Any]]] = []
            killed_epoch_0 = False

            def on_event(kind: str, payload: dict[str, Any]) -> None:
                nonlocal killed_epoch_0
                events.append((kind, payload))
                if kind == "checkpoint" and payload.get("step") == 1 and not killed_epoch_0:
                    killed_epoch_0 = True
                    deps = list(w.akash.active())
                    self.assertEqual(1, len(deps))
                    dep = deps[0]
                    assert dep.box is not None
                    dep.box.kill_jobs()
                    w.akash._close(dep)

            py = sys.executable
            script = f"""{py} -c '
import hashlib, json, os, pathlib, time
ckpt = pathlib.Path(os.environ["BARGE_CKPT"])
ckpt.mkdir(parents=True, exist_ok=True)
epoch = int(os.environ["BARGE_EPOCH"])
manifest_path = ckpt / "manifest.json"
if not manifest_path.exists():
    payload = b"step1-weights-v1"
    (ckpt / "weights.bin").write_bytes(payload)
    sha = hashlib.sha256(payload).hexdigest()
    tmp = ckpt / "manifest.json.tmp"
    tmp.write_text(json.dumps({{"step": 1, "epoch": epoch, "files": {{"weights.bin": sha}}}}))
    tmp.replace(manifest_path)
    time.sleep(60)
else:
    data = json.loads(manifest_path.read_text())
    assert data["step"] == 1
    assert (ckpt / "weights.bin").read_bytes() == b"step1-weights-v1"
    payload2 = b"step2-weights-v2"
    (ckpt / "weights.bin").write_bytes(payload2)
    sha2 = hashlib.sha256(payload2).hexdigest()
    tmp = ckpt / "manifest.json.tmp"
    tmp.write_text(json.dumps({{"step": 2, "epoch": epoch, "files": {{"weights.bin": sha2}}}}))
    tmp.replace(manifest_path)
    out = pathlib.Path("out")
    out.mkdir(parents=True, exist_ok=True)
    (out / "result.txt").write_text(f"restored-from-step1-epoch{{epoch}}")
'"""
            out_file = w.root / "result.txt"
            ckpt_dir = w.root / "ckpts"
            res = run_durable(
                w.env,
                box_name("durable-train"),
                GPU,
                script,
                gets=[f"out/result.txt:{out_file}"],
                ckpt_local_dir=ckpt_dir,
                max_epochs=3,
                sync_every_s=0.2,
                unreachable_min=0.5,
                budget=w.env.budget(600),
                on_event=on_event,
            )

            self.assertEqual(Kind.OK, res.kind)
            self.assertEqual(2, res.data["epochs"])
            self.assertEqual(1, res.data["failovers"])
            self.assertGreaterEqual(res.data["checkpoints_synced"], 2)
            self.assertEqual("restored-from-step1-epoch1", out_file.read_text())
            self.assertEqual([], w.akash.active())
            self.assertEqual(2, len(w.akash.deployments))
            providers_used = [
                d.provider.address for d in w.akash.deployments.values() if d.provider is not None
            ]
            self.assertEqual(
                ["akash1provideraaaaaaaa", "akash1providerbbbbbbbb"],
                providers_used,
            )
            self.assertTrue(res.data["receipt"]["closed_verified"])
            self.assertTrue((ckpt_dir / "epoch_0" / "step_1" / "weights.bin").exists())
            self.assertTrue((ckpt_dir / "epoch_1" / "step_2" / "weights.bin").exists())
            event_names = [name for name, _ in events]
            self.assertIn("checkpoint", event_names)
            self.assertIn("failover", event_names)
            self.assertIn("completed", event_names)
            can = read_boxes.canary(w.env, w.env.budget(60))
            self.assertEqual(0, can.data["ours"])

    def test_zombie_unconfirmed_close_reserves_worst_case_budget(self) -> None:
        with world() as w:
            # 820 uact/block at 6s/block = $0.492/h.
            # With hours=1.0, max_usd_hr=0.50, budget_usd=0.49:
            # Epoch 0 gets runtime = 0.49 / 0.50 = 0.98h.
            # A CLOSE_UNCONFIRMED epoch 0 reserves 0.98 * $0.492 = $0.48216,
            # leaving $0.00784 (56.4s at $0.50/h < 120s), so failover MUST halt!
            w.akash.providers = [
                Provider("akash1provideraaaaaaaa", uact=820.0),
                Provider("akash1providerbbbbbbbb", uact=820.0),
            ]
            w.akash.faults.close_stuck = True
            events: list[tuple[str, dict[str, Any]]] = []
            killed_epoch_0 = False

            def on_event(kind: str, payload: dict[str, Any]) -> None:
                nonlocal killed_epoch_0
                events.append((kind, payload))
                if kind == "checkpoint" and payload.get("step") == 1 and not killed_epoch_0:
                    killed_epoch_0 = True
                    dep = w.akash.active()[0]
                    assert dep.box is not None
                    dep.box.stop()
                    dep.box.kill_jobs()

            py = sys.executable
            script = f"""{py} -c '
import hashlib, json, os, pathlib, time
ckpt = pathlib.Path(os.environ["BARGE_CKPT"])
ckpt.mkdir(parents=True, exist_ok=True)
epoch = int(os.environ["BARGE_EPOCH"])
payload = b"step1"
(ckpt / "weights.bin").write_bytes(payload)
sha = hashlib.sha256(payload).hexdigest()
manifest = {{"step": 1, "epoch": epoch, "files": {{"weights.bin": sha}}}}
(ckpt / "manifest.json").write_text(json.dumps(manifest))
time.sleep(60)
'"""
            tight_spec = BoxSpec(
                gpu_models=("rtx4090",),
                gpus=1,
                cpu=4,
                mem="16Gi",
                disk="20Gi",
                hours=1.0,
                max_usd_hr=0.50,
                budget_usd=0.49,
                image=IMG,
            )
            with self.assertRaises(BudgetExceeded):
                run_durable(
                    w.env,
                    box_name("zombie-cap"),
                    tight_spec,
                    script,
                    ckpt_local_dir=w.root / "ckpts-tight",
                    max_epochs=3,
                    sync_every_s=0.2,
                    unreachable_min=0.2,
                    budget=w.env.budget(600),
                    on_event=on_event,
                )

            self.assertEqual(1, len(w.akash.deployments))
            self.assertIn("budget_halted", [name for name, _ in events])
            reader = w.env.reader()
            try:
                live = reader.live_runs()
            finally:
                reader.close()
            self.assertEqual(1, len(live))
            self.assertEqual(BoxPhase.CLOSE_UNCONFIRMED, live[0].attempts[0].phase)

        # Now verify that when budget IS sufficient after reserving zombie epoch 0 ($0.492),
        # epoch 1 still provisions and succeeds without breaching budget ($0.80).
        with world() as w2:
            w2.akash.providers = [
                Provider("akash1provideraaaaaaaa", uact=820.0),
                Provider("akash1providerbbbbbbbb", uact=820.0),
            ]
            killed_epoch_0 = False

            def on_event2(kind: str, payload: dict[str, Any]) -> None:
                nonlocal killed_epoch_0
                if kind == "checkpoint" and payload.get("step") == 1 and not killed_epoch_0:
                    killed_epoch_0 = True
                    w2.akash.faults.close_stuck = True
                    dep = w2.akash.active()[0]
                    assert dep.box is not None
                    dep.box.stop()
                    dep.box.kill_jobs()

            py = sys.executable
            script2 = f"""{py} -c '
import hashlib, json, os, pathlib, time
ckpt = pathlib.Path(os.environ["BARGE_CKPT"])
ckpt.mkdir(parents=True, exist_ok=True)
epoch = int(os.environ["BARGE_EPOCH"])
manifest_path = ckpt / "manifest.json"
if epoch == 0:
    payload = b"step1"
    (ckpt / "weights.bin").write_bytes(payload)
    sha = hashlib.sha256(payload).hexdigest()
    manifest = {{"step": 1, "epoch": epoch, "files": {{"weights.bin": sha}}}}
    (ckpt / "manifest.json").write_text(json.dumps(manifest))
    time.sleep(60)
else:
    assert (ckpt / "weights.bin").read_bytes() == b"step1"
    pathlib.Path("done.txt").write_text("ok-epoch-1")
'"""
            roomy_spec = BoxSpec(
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

            # Allow epoch 1 close to succeed cleanly after epoch 0 stayed CLOSE_UNCONFIRMED.
            def clear_close_stuck(kind: str, payload: dict[str, Any]) -> None:
                on_event2(kind, payload)
                if kind == "failover":
                    w2.akash.faults.close_stuck = False

            out2 = w2.root / "done.txt"
            res2 = run_durable(
                w2.env,
                box_name("zombie-roomy"),
                roomy_spec,
                script2,
                gets=[f"done.txt:{out2}"],
                ckpt_local_dir=w2.root / "ckpts-roomy",
                max_epochs=3,
                sync_every_s=0.2,
                unreachable_min=0.2,
                budget=w2.env.budget(600),
                on_event=clear_close_stuck,
            )
            self.assertEqual(Kind.OK, res2.kind)
            self.assertEqual("ok-epoch-1", out2.read_text())
            self.assertEqual(2, res2.data["epochs"])
            # Epoch 0 CLOSE_UNCONFIRMED reserves (3600 - bid_wait_s) / 3600 * $0.492 ~= $0.4893
            # (versus ~$0.0003 if only elapsed wall time were counted).
            self.assertGreaterEqual(res2.data["total_cost_usd"], 0.48)
            self.assertLessEqual(res2.data["total_cost_usd"], 0.80)
            self.assertFalse(res2.data["receipt"]["closed_verified"])

    def test_user_code_failure_fails_fast_without_failover(self) -> None:
        with world() as w:
            events: list[tuple[str, dict[str, Any]]] = []
            with self.assertRaises(JobFailed) as ctx:
                run_durable(
                    w.env,
                    box_name("user-err"),
                    GPU,
                    "exit 7",
                    ckpt_local_dir=w.root / "ckpts",
                    max_epochs=3,
                    sync_every_s=0.2,
                    unreachable_min=0.5,
                    budget=w.env.budget(600),
                    on_event=lambda k, p: events.append((k, p)),
                )
            self.assertEqual(7, ctx.exception.data["job_exit"])
            self.assertEqual(1, len(w.akash.deployments))
            self.assertEqual([], w.akash.active())
            self.assertNotIn("failover", [k for k, _ in events])
            can = read_boxes.canary(w.env, w.env.budget(60))
            self.assertEqual(0, can.data["ours"])

    def test_evidence_based_provider_scoring(self) -> None:
        now = 1_800_000_000.0
        with world() as w:
            # Write realistic ledger rows to SQLite and query them back through reader.ledger().
            rows_in = [
                # p_clean: 1 start, 0 restarts, 0 close_unconfirmed, fast ready_after_s=15
                {
                    "provider": "p_clean",
                    "image": IMG,
                    "kind": "box",
                    "start_failed": False,
                    "created": now - 7200,
                    "closed": now - 3600,
                    "boot_s": 10.0,
                    "ready_after_s": 15.0,
                    "restarts": 0,
                    "phase": "closed",
                },
                # p_flaky: 1 start, 4 restarts in 1h, 1 close_unconfirmed, slow ready_after_s=240
                {
                    "provider": "p_flaky",
                    "image": IMG,
                    "kind": "box",
                    "start_failed": False,
                    "created": now - 7200,
                    "closed": now - 3600,
                    "boot_s": 10.0,
                    "ready_after_s": 240.0,
                    "restarts": 4,
                    "phase": "close_unconfirmed",
                },
            ]
            with w.env.writer().write_tx() as tx:
                for idx, row in enumerate(rows_in):
                    tx.append_ledger(LedgerRow(w.env.installation + f":r{idx}", 0, row), now)
            reader = w.env.reader()
            try:
                loaded = reader.ledger()
            finally:
                reader.close()

        hist = provider_history(loaded, IMG, now)
        self.assertEqual(0.0, hist["p_clean"].restarts_per_hour)
        self.assertEqual(0, hist["p_clean"].close_unconfirmed)
        self.assertEqual(15.0, hist["p_clean"].ready_s)
        self.assertEqual(4.0, hist["p_flaky"].restarts_per_hour)
        self.assertEqual(1, hist["p_flaky"].close_unconfirmed)
        self.assertEqual(240.0, hist["p_flaky"].ready_s)

        offers = [
            Offer(provider="p_flaky", gpu_model="rtx4090", usd_hr=0.50, uact=50.0),
            Offer(provider="p_clean", gpu_model="rtx4090", usd_hr=0.52, uact=52.0),
            Offer(provider="p_cold", gpu_model="rtx4090", usd_hr=0.50, uact=50.0),
        ]
        ranked = rank_offers(offers, max_usd_hr=1.0, deny=set(), history=hist)
        # Warm providers within 25% of cheapest go to tier 0, with p_clean beating p_flaky.
        self.assertEqual(["p_clean", "p_flaky", "p_cold"], [o.provider for o in ranked])
        chosen = choose_offer(offers, max_usd_hr=1.0, deny=set(), history=hist)
        assert chosen is not None
        self.assertEqual("p_clean", chosen.provider)

        # Within the same tier, each individual penalty strictly increases score.
        base = Offer(provider="p", gpu_model="rtx4090", usd_hr=0.50, uact=50.0)
        s_clean = provider_score(base, 0.50, ProviderHistory(started=1, ready_s=10.0))
        s_restarts = provider_score(
            base, 0.50, ProviderHistory(started=1, restarts_per_hour=2.0, ready_s=10.0)
        )
        s_unconf = provider_score(
            base, 0.50, ProviderHistory(started=1, close_unconfirmed=1, ready_s=10.0)
        )
        s_slow = provider_score(base, 0.50, ProviderHistory(started=1, ready_s=200.0))
        self.assertLess(s_clean, s_restarts)
        self.assertLess(s_clean, s_unconf)
        self.assertLess(s_clean, s_slow)

    def test_zombie_epoch_cannot_overwrite_newer_epoch_checkpoint(self) -> None:
        self.assertTrue(fenced_epoch_valid(1, 1))
        self.assertFalse(fenced_epoch_valid(1, 0))
        self.assertFalse(fenced_epoch_valid(2, 1))

        with world() as w:
            from fakes import Box

            zombie_box = Box(w.root / "zombie_w", w.root / "zombie_rt", "tok0", "run0")
            active_box = Box(w.root / "active_w", w.root / "active_rt", "tok1", "run1")
            zombie_box.start(fresh_boot=True)
            active_box.start(fresh_boot=True)
            try:
                zombie_client = BoxClient(RequestsTransport(), zombie_box.url, "tok0")
                active_client = BoxClient(RequestsTransport(), active_box.url, "tok1")
                budget = w.env.budget(60)
                ckpt_dir = w.root / "ckpt_local"
                tracker = CheckpointTracker(
                    ckpt_local_dir=ckpt_dir,
                    remote_ckpt_dir=rel_remote_path(".barge-ckpt"),
                    active_epoch=1,
                )

                # Epoch 1 writes valid step 2 checkpoint.
                epoch1_ckpt = w.root / "active_w" / ".barge-ckpt"
                epoch1_ckpt.mkdir(parents=True, exist_ok=True)
                good_bytes = b"epoch1-step2-good"
                (epoch1_ckpt / "weights.bin").write_bytes(good_bytes)
                (epoch1_ckpt / "manifest.json").write_text(
                    json.dumps(
                        {
                            "step": 2,
                            "epoch": 1,
                            "files": {"weights.bin": _sha256_bytes(good_bytes)},
                        }
                    )
                )
                landed = tracker.sync_from_client(active_client, writer_epoch=1, budget=budget)
                self.assertEqual(ckpt_dir / "epoch_1" / "step_2", landed)

                # Zombie epoch 0 tries to push a higher step (99) after fencing to epoch 1.
                zombie_ckpt = w.root / "zombie_w" / ".barge-ckpt"
                zombie_ckpt.mkdir(parents=True, exist_ok=True)
                bad_bytes = b"zombie-epoch0-corrupt"
                (zombie_ckpt / "weights.bin").write_bytes(bad_bytes)
                (zombie_ckpt / "manifest.json").write_text(
                    json.dumps(
                        {
                            "step": 99,
                            "epoch": 0,
                            "files": {"weights.bin": _sha256_bytes(bad_bytes)},
                        }
                    )
                )
                # Case A: zombie writer claims writer_epoch=0 -> fenced out immediately.
                self.assertIsNone(
                    tracker.sync_from_client(zombie_client, writer_epoch=0, budget=budget)
                )
                # Case B: even if writer_epoch=1, manifest epoch=0 is fenced out.
                self.assertIsNone(
                    tracker.sync_from_client(zombie_client, writer_epoch=1, budget=budget)
                )

                # Active epoch 1 step 2 remains untouched and authoritative.
                self.assertEqual(1, tracker.latest_epoch)
                self.assertEqual(2, tracker.latest_step)
                self.assertEqual(ckpt_dir / "epoch_1" / "step_2", tracker.latest_dir)
                self.assertEqual(
                    good_bytes,
                    (ckpt_dir / "epoch_1" / "step_2" / "weights.bin").read_bytes(),
                )
                self.assertFalse((ckpt_dir / "epoch_0" / "step_99").exists())
            finally:
                zombie_box.stop()
                zombie_box.kill_jobs()
                active_box.stop()
                active_box.kill_jobs()


if __name__ == "__main__":
    unittest.main()
