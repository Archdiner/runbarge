from __future__ import annotations

import hashlib
import os
import random
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fakes import Deployment, world

from barge.akash.clock import utc_day
from barge.akash.console import parse_bids
from barge.kernel.accounting import (
    AttemptCost,
    BlockTime,
    Rates,
    RunCost,
    attempt_spend,
    worst_case_spend,
)
from barge.kernel.decisions import Offer, budget_allows, choose_offer
from barge.kernel.ids import box_name, install_id, run_id, run_token
from barge.kernel.inventory import local_rows
from barge.kernel.ledger import provider_stats, spend_summary
from barge.kernel.outcome import (
    EXIT_CODES,
    Cancelled,
    DownloadFailed,
    InvalidInput,
    Kind,
    StartFailed,
    ok,
)
from barge.kernel.records import AttemptUpdate, CancelInfo, Owner, RunRecord
from barge.kernel.sdl import render
from barge.kernel.spec import DEFAULT_GPU_MODELS, BoxSpec
from barge.kernel.state import (
    BoxEvent,
    BoxPhase,
    JobPhase,
    job_event_from_report,
    job_transition,
)
from barge.kernel.tags import Owner as TagOwner
from barge.kernel.tags import placement_name, read_tag
from barge.remote.agent import Agent, BadRequest
from barge.remote.staging import download, local_target
from barge.store.liveness import hold
from barge.surfaces.cli import render as cli_render
from barge.workflows import pypi
from barge.workflows.read import boxes as read_boxes
from barge.workflows.read import doctor as read_doctor
from barge.workflows.views import receipt
from barge.workflows.write import account, down, up

NOW = 1_800_000_000.0
RATES = Rates(BlockTime(6.0, "configured", 0), 1.0)
CPU = BoxSpec(gpus=0, cpu=1, mem="1Gi", disk="2Gi", hours=1, max_usd_hr=0.05)


def bid(provider: str, uact: float, model: str = "a100") -> dict:
    return {
        "bid": {
            "id": {"provider": provider, "gseq": 1, "oseq": 1, "dseq": "1"},
            "price": {"amount": str(uact), "denom": "uact"},
            "state": "open",
            "resources_offer": [
                {"resources": {"gpu": {"attributes": [{"key": f"vendor/nvidia/model/{model}"}]}}}
            ],
        }
    }


def cpu_bid(provider: str, uact: float) -> dict:
    return {
        "bid": {
            "id": {"provider": provider, "gseq": 1, "oseq": 1},
            "price": {"amount": str(uact)},
            "state": "open",
            "resources_offer": [{"resources": {}}],
        }
    }


def row(**kw: object) -> dict:
    base = {"id": "b", "kind": "box", "dseq": "", "est_cost_usd": 0.0, "closed": NOW - 60}
    return {**base, **kw}


def new_record(w: object, name: str, token: str, created: float | None = None) -> RunRecord:
    now = w.clock.now()
    started = now - 60 if created is None else created
    record = RunRecord(
        run=run_id(w.env.installation, run_token(token)),
        name=box_name(name),
        kind="box",
        spec=CPU,
        created=started,
        deadline=started + 3600,
        owner=Owner(4121, "", "other-host"),
    )
    with w.env.writer().write_tx() as tx:
        tx.create_run(record)
        tx.add_attempt(record.run, started, started + 3600)
    return record


def seed_leased(
    w: object, name: str, token: str, dseq: str, uact: float = 1000.0
) -> tuple[RunRecord, int]:
    record = new_record(w, name, token)
    with w.env.writer().write_tx() as tx:
        tx.apply(record.run, 0, BoxEvent.POST_SENT)
        tx.apply(record.run, 0, BoxEvent.DEPLOYMENT_CREATED, AttemptUpdate(dseq=dseq))
        tx.apply(
            record.run,
            0,
            BoxEvent.LEASE_CREATED,
            AttemptUpdate(provider="p1", gpu="a100", uact=uact, leased_at=w.clock.now() - 3600),
        )
    return record, 0


def seed_ready(w: object, name: str, token: str, dseq: str, uact: float = 1000.0) -> RunRecord:
    record = new_record(w, name, token)
    with w.env.writer().write_tx() as tx:
        tx.apply(record.run, 0, BoxEvent.POST_SENT)
        tx.apply(record.run, 0, BoxEvent.DEPLOYMENT_CREATED, AttemptUpdate(dseq=dseq))
        tx.apply(
            record.run,
            0,
            BoxEvent.LEASE_CREATED,
            AttemptUpdate(provider="p1", gpu="a100", uact=uact, leased_at=w.clock.now() - 60),
        )
        tx.apply(record.run, 0, BoxEvent.URI_SEEN, AttemptUpdate(url="http://127.0.0.1:9"))
        tx.apply(
            record.run,
            0,
            BoxEvent.HEALTH_OK,
            AttemptUpdate(boot_id="b" * 16, ready_at=w.clock.now() - 30),
        )
    return record


class BidParsingTest(unittest.TestCase):
    def test_parses_and_sorts(self) -> None:
        bids = parse_bids([bid("b", 3241), bid("a", 1052)], RATES.usd_hr)
        self.assertEqual(["a", "b"], [b.offer.provider for b in bids])
        self.assertAlmostEqual(0.6312, bids[0].offer.usd_hr, places=4)
        self.assertAlmostEqual(1.9446, bids[1].offer.usd_hr, places=4)
        self.assertEqual("a100", bids[0].offer.gpu_model)
        self.assertEqual(1, bids[0].offer.gseq)

    def test_cpu_bid_has_no_gpu_model(self) -> None:
        bids = parse_bids([cpu_bid("cpu", 6)], RATES.usd_hr)
        self.assertEqual("cpu", bids[0].offer.gpu_model)

    def test_deny_and_cap_filter(self) -> None:
        offers = [
            Offer("cheap-denied", "a100", 0.1, 167),
            Offer("too-much", "a100", 2.0, 3333),
            Offer("good", "a100", 0.5, 833),
            Offer("better", "a100", 0.3, 500),
        ]
        chosen = choose_offer(offers, 1.0, {"cheap-denied"})
        assert chosen is not None
        self.assertEqual("better", chosen.provider)
        self.assertIsNone(choose_offer(offers, 0.05, set()))
        preferred = choose_offer(offers, 1.0, {"cheap-denied"}, prefer="good")
        assert preferred is not None
        self.assertEqual("good", preferred.provider)
        self.assertFalse(budget_allows(1.0, 1.0, 1.0, 2.0))
        self.assertTrue(budget_allows(0.0, 0.0, 1.0, 2.0))
        self.assertTrue(budget_allows(0.5, 0.5, 1.0, 2.0))


class CostSummaryTest(unittest.TestCase):
    def test_never_ready_attempts_count_toward_today(self) -> None:
        rows = [
            row(kind="attempt", dseq="d1", est_cost_usd=0.17, start_failed=True),
            row(dseq="d2", est_cost_usd=0.02),
        ]
        out = spend_summary(rows, [], NOW)
        self.assertEqual(0.19, out["today_usd"])
        self.assertEqual(0.17, out["never_ready_usd"])

    def test_akash_billed_amount_replaces_the_estimate(self) -> None:
        rows = [row(dseq="d1", est_cost_usd=0.10)]
        out = spend_summary(rows, [], NOW, actual={"d1": 0.13})
        self.assertEqual(0.13, out["today_usd"])
        self.assertEqual(0.13, out["items"][0]["actual_usd"])

    def test_open_boxes_add_what_they_have_spent_so_far(self) -> None:
        attempt = AttemptCost(
            epoch=0,
            phase=BoxPhase.READY,
            uact_per_block=1000.0,
            leased_at=NOW - 1800,
            closed_at=None,
            runtime_deadline=NOW + 1800,
        )
        so_far = attempt_spend(attempt, RATES, NOW)
        self.assertAlmostEqual(0.3, so_far, places=6)
        live = [
            {
                "box": "b3",
                "phase": "leased",
                "usd_hr": 0.6,
                "so_far_usd": round(so_far, 6),
            }
        ]
        out = spend_summary([], live, NOW)
        self.assertEqual(0.3, out["open"][0]["so_far_usd"])
        self.assertEqual(0.3, out["today_usd"])

    def test_account_totals_come_from_akash_days(self) -> None:
        today = utc_day(NOW)
        out = spend_summary([], [], NOW, account_days={today: 0.56, utc_day(NOW - 86400): 7.37})
        self.assertEqual(0.56, out["account_today_usd"])
        self.assertEqual(7.93, out["account_week_usd"])

    def test_rows_older_than_a_week_are_left_out(self) -> None:
        rows = [row(est_cost_usd=5.0, closed=NOW - 8 * 86400)]
        out = spend_summary(rows, [], NOW)
        self.assertEqual(0.0, out["week_usd"])
        self.assertEqual([], out["items"])

    def test_week_includes_earlier_days_but_today_does_not(self) -> None:
        rows = [row(est_cost_usd=1.0, closed=NOW - 3 * 86400), row(est_cost_usd=0.5)]
        out = spend_summary(rows, [], NOW)
        self.assertEqual(0.5, out["today_usd"])
        self.assertEqual(1.5, out["week_usd"])


class GuaranteeTest(unittest.TestCase):
    def test_g1_crash_after_create_leaves_no_orphan(self) -> None:
        with world(orphan_grace_s=0) as w:
            orphan = run_id(w.env.installation, run_token("aaaaaaaaaaaaaaaa"))
            w.akash.deployments["9001"] = Deployment(
                "9001", f"profiles:\n  placement:\n    {placement_name(orphan)}:\n"
            )
            result = up.reconcile(w.env, w.env.budget(60), apply_changes=True)
            self.assertIn("9001", result.closed)
            self.assertEqual([], w.akash.active())

    def test_g1_grace_holds_before_closing(self) -> None:
        with world(orphan_grace_s=600) as w:
            record = new_record(w, "grace", "bbbbbbbbbbbbbbbb")
            with w.env.writer().write_tx() as tx:
                tx.apply(record.run, 0, BoxEvent.POST_SENT)
            result = up.reconcile(w.env, w.env.budget(60), apply_changes=True)
            self.assertEqual([], result.freed)
            reader = w.env.reader()
            try:
                self.assertIsNotNone(reader.run(record.run))
            finally:
                reader.close()

            with w.env.writer().write_tx() as tx:
                tx.conn.execute(
                    "UPDATE attempts SET created = ? WHERE run_id = ? AND epoch = 0",
                    (w.clock.now() - 1000, record.run),
                )
            result = up.reconcile(w.env, w.env.budget(60), apply_changes=True)
            self.assertIn("grace", result.freed)
            reader = w.env.reader()
            try:
                found = reader.run(record.run)
            finally:
                reader.close()
            assert found is not None
            self.assertIsNotNone(found.ended)

    def test_g1_dry_run_does_not_close_orphan(self) -> None:
        with world() as w:
            orphan = run_id(w.env.installation, run_token("cccccccccccccccc"))
            w.akash.deployments["9002"] = Deployment(
                "9002", f"profiles:\n  placement:\n    {placement_name(orphan)}:\n"
            )
            dry = up.reconcile(w.env, w.env.budget(60), apply_changes=False)
            self.assertIn("9002", dry.orphans)
            self.assertEqual("active", w.akash.deployments["9002"].state)

            applied = up.reconcile(w.env, w.env.budget(60), apply_changes=True)
            self.assertIn("9002", applied.closed)
            self.assertEqual("closed", w.akash.deployments["9002"].state)

    def test_g1_live_lock_blocks_cleanup(self) -> None:
        with world() as w:
            record = seed_ready(w, "locked", "dddddddddddddddd", "9003")
            w.akash.deployments["9003"] = Deployment("9003", "env: []\n", state="closed")
            lease = hold(w.env.root, record.run)
            assert lease is not None
            try:
                result = up.reconcile(w.env, w.env.budget(60), apply_changes=True)
                self.assertEqual([], result.freed)
            finally:
                lease.release()
            result = up.reconcile(w.env, w.env.budget(60), apply_changes=True)
            self.assertIn("locked", result.freed)

    def test_g2_foreign_deployment_is_untouched(self) -> None:
        with world() as w:
            foreign = run_id(install_id("0000000000000001"), run_token("eeeeeeeeeeeeeeee"))
            w.akash.deployments["9004"] = Deployment(
                "9004", f"profiles:\n  placement:\n    {placement_name(foreign)}:\n"
            )
            result = up.reconcile(w.env, w.env.budget(60), apply_changes=True)
            self.assertTrue(result.foreign)
            self.assertEqual("active", w.akash.deployments["9004"].state)

    def test_g3_offer_choice_never_denied_or_over_cap(self) -> None:
        offers = [
            Offer("cheap-denied", "a100", 0.1, 167),
            Offer("too-much", "a100", 2.0, 3333),
            Offer("good", "a100", 0.5, 833),
            Offer("better", "a100", 0.3, 500),
        ]
        best = choose_offer(offers, 1.0, {"cheap-denied"})
        assert best is not None
        self.assertEqual("better", best.provider)
        self.assertIsNone(choose_offer(offers, 0.05, set()))
        self.assertEqual("x", choose_offer([Offer("x", "a100", 1.0, 1667)], 1.0, set()).provider)
        edge = choose_offer([Offer("x", "a100", 1.0 + 1e-9, 1667)], 1.0, set())
        assert edge is not None
        self.assertEqual("x", edge.provider)
        self.assertIsNone(choose_offer([Offer("x", "a100", 1.0, 1667)], 0.99, set()))

    def test_g4_success_only_on_exit_zero(self) -> None:
        self.assertIs(
            JobPhase.SUCCEEDED,
            job_transition(JobPhase.RUNNING, job_event_from_report("exited", 0)),
        )
        self.assertIs(
            JobPhase.FAILED,
            job_transition(JobPhase.RUNNING, job_event_from_report("exited", 7)),
        )
        self.assertIs(
            JobPhase.LOST, job_transition(JobPhase.RUNNING, job_event_from_report("lost", None))
        )
        self.assertIs(
            JobPhase.RUNNING,
            job_transition(JobPhase.RUNNING, job_event_from_report("running", None)),
        )
        self.assertIs(
            JobPhase.SUCCEEDED,
            job_transition(JobPhase.SUCCEEDED, job_event_from_report("exited", 1)),
        )

    def test_outcome_codes(self) -> None:
        self.assertEqual(0, EXIT_CODES[Kind.OK])
        self.assertEqual(1, EXIT_CODES[Kind.JOB_FAILED])
        self.assertEqual(3, EXIT_CODES[Kind.JOB_LOST])
        self.assertEqual(4, EXIT_CODES[Kind.BOX_UNREACHABLE])
        self.assertEqual(5, EXIT_CODES[Kind.CLOSE_UNCONFIRMED])
        self.assertEqual(10, EXIT_CODES[Kind.NO_OFFER])

    def test_g7_open_is_idempotent(self) -> None:
        with world() as w:
            first = up.start_box(w.env, box_name("same"), CPU, w.env.budget(600))
            second = up.start_box(w.env, box_name("same"), CPU, w.env.budget(600))
            self.assertEqual(first.run, second.run)
            self.assertEqual(1, len(w.akash.deployments))
            down.down(w.env, box_name("same"), w.env.budget(600))

    def test_g5_download_is_exact_or_absent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = local_target(str(Path(tmp) / "out"))
            data = os.urandom(250_000)
            with self.assertRaises(DownloadFailed):
                download(lambda off, n: data[off : off + n], len(data), "deadbeef", target, 100_000)
            self.assertFalse(target.path.exists())
            leftovers = [p.name for p in Path(tmp).iterdir() if "part" in p.name]
            self.assertEqual([], leftovers)

    def test_g5_bad_commit_leaves_no_final_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            agent = Agent(str(Path(tmp) / "w"), "tok", str(Path(tmp) / "rt"))
            data = os.urandom(1000)
            upload = "a" * 16
            agent.put("x", {"upload": upload, "offset": "0", "total": "1000"}, data)
            with self.assertRaises(BadRequest):
                agent.commit({"path": "x", "upload": upload, "sha": "0" * 64})
            self.assertFalse((Path(tmp) / "w" / "x").exists())

            agent.put("x", {"upload": upload, "offset": "0", "total": "1000"}, data)
            agent.commit({"path": "x", "upload": upload, "sha": hashlib.sha256(data).hexdigest()})
            self.assertTrue((Path(tmp) / "w" / "x").exists())

    def test_g5_chunks_reordered_duplicated_and_retried(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            agent = Agent(str(Path(tmp) / "w"), "tok", str(Path(tmp) / "rt"))
            data = os.urandom(3_500_000)
            chunk = 1_000_000
            upload = "b" * 16
            for index in (2, 0, 1, 3, 0):
                agent.put(
                    "x",
                    {
                        "upload": upload,
                        "offset": str(index * chunk),
                        "total": str(len(data)),
                    },
                    data[index * chunk : (index + 1) * chunk],
                )
            agent.commit({"path": "x", "upload": upload, "sha": hashlib.sha256(data).hexdigest()})
            self.assertEqual(data, (Path(tmp) / "w" / "x").read_bytes())

    def test_g5_dropped_chunk_never_commits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            agent = Agent(str(Path(tmp) / "w"), "tok", str(Path(tmp) / "rt"))
            data = os.urandom(2_000_000)
            upload = "c" * 16
            agent.put("x", {"upload": upload, "offset": "0", "total": "2000000"}, data[:1_000_000])
            with self.assertRaises(BadRequest):
                agent.commit(
                    {"path": "x", "upload": upload, "sha": hashlib.sha256(data).hexdigest()}
                )
            self.assertFalse((Path(tmp) / "w" / "x").exists())

    def test_fifty_seeds_hold_g1_g2_g7(self) -> None:
        for seed in range(50):
            rng = random.Random(seed)
            choice = rng.random()
            with world() as w:
                if choice < 0.34:
                    which = f"8{seed:05d}"
                    orphan = run_id(w.env.installation, run_token(f"{seed:016x}"))
                    w.akash.deployments[which] = Deployment(
                        which, f"profiles:\n  placement:\n    {placement_name(orphan)}:\n"
                    )
                    result = up.reconcile(w.env, w.env.budget(60), apply_changes=True)
                    self.assertIn(which, result.closed)
                    self.assertEqual([], w.akash.active())
                elif choice < 0.67:
                    which = f"9{seed:05d}"
                    foreign = run_id(install_id("0000000000000001"), run_token(f"{seed:016x}"))
                    w.akash.deployments[which] = Deployment(
                        which, f"profiles:\n  placement:\n    {placement_name(foreign)}:\n"
                    )
                    up.reconcile(w.env, w.env.budget(60), apply_changes=True)
                    self.assertEqual("active", w.akash.deployments[which].state)
                else:
                    name = f"g7-{seed}"
                    first = up.start_box(w.env, box_name(name), CPU, w.env.budget(600))
                    second = up.start_box(w.env, box_name(name), CPU, w.env.budget(600))
                    self.assertEqual(first.run, second.run)
                    self.assertEqual(1, len(w.akash.deployments))
                    down.down(w.env, box_name(name), w.env.budget(600))


class OnboardingTest(unittest.TestCase):
    def test_guides_when_pip_is_missing(self) -> None:
        with (
            patch.object(account.importlib.util, "find_spec", return_value=None),
            patch.object(account.shutil, "which", return_value=None),
            patch.object(account.sys, "prefix", "/opt/venv"),
        ):
            self.assertIsNone(account.upgrade_command())

    def test_uses_uv_tool_with_no_cache(self) -> None:
        with (
            patch.object(account.importlib.util, "find_spec", return_value=None),
            patch.object(account.shutil, "which", return_value="/usr/bin/uv"),
            patch.object(account.sys, "prefix", "/home/u/.local/share/uv/tools/runbarge"),
        ):
            command = account.upgrade_command()
        self.assertEqual(["uv", "tool", "upgrade", "--no-cache", "runbarge"], command)

    def test_already_latest_runs_nothing(self) -> None:
        with world() as w:
            w.env.version = "0.2.0"
            with (
                patch.object(account, "cached_latest", return_value="0.0.1"),
                patch.object(account.subprocess, "run") as run,
            ):
                result = account.update(w.env, False, {})
        self.assertFalse(result.data["updated"])
        self.assertEqual(0, result.exit_code)
        run.assert_not_called()

    def test_pinned_install_is_not_reported_as_updated(self) -> None:
        with world() as w:
            w.env.version = "0.2.0"
            finished = SimpleNamespace(returncode=0, stdout="")
            with (
                patch.object(account, "cached_latest", return_value="9.9.9"),
                patch.object(account, "upgrade_command", return_value=["uv", "tool", "upgrade"]),
                patch.object(account, "installed_version", return_value="0.1.6"),
                patch.object(account.subprocess, "run", return_value=finished),
                self.assertRaises(StartFailed) as ctx,
            ):
                account.update(w.env, False, {})
        self.assertFalse(ctx.exception.data["updated"])
        self.assertIn("0.1.6", ctx.exception.message)

    def test_check_installs_nothing(self) -> None:
        with world() as w:
            w.env.version = "0.2.0"
            with (
                patch.object(account, "cached_latest", return_value="9.9.9"),
                patch.object(account.subprocess, "run") as run,
            ):
                result = account.update(w.env, True, {})
        self.assertTrue(result.data["update_available"])
        self.assertTrue(result.data["checked"])
        self.assertFalse(result.data["updated"])
        self.assertEqual(0, result.exit_code)
        run.assert_not_called()

    def test_cache_avoids_a_second_request(self) -> None:
        calls = []

        def fake_fetch(transport: object, timeout: float) -> str:
            calls.append((transport, timeout))
            return "9.9.9"

        with world() as w, patch.object(account, "fetch_latest", side_effect=fake_fetch):
            first = account.cached_latest(w.env, 1.0, {})
            second = account.cached_latest(w.env, 1.0, {})
        self.assertEqual("9.9.9", first)
        self.assertEqual("9.9.9", second)
        self.assertEqual(1, len(calls))

    def test_env_disables_the_check(self) -> None:
        with world() as w:
            with patch.object(account, "fetch_latest") as fetch:
                self.assertIsNone(account.cached_latest(w.env, 1.0, {"BARGE_NO_UPDATE_CHECK": "1"}))
            fetch.assert_not_called()

    def test_notice_once_per_session_then_again_for_a_new_session(self) -> None:
        with world() as w:
            w.env.version = "0.2.0"
            env_vars = {"BARGE_NO_UPDATE_CHECK": "", "BARGE_SESSION_ID": ""}
            with (
                patch.object(account, "fetch_latest", return_value="9.9.9"),
                patch.object(account.os, "getsid", return_value=111),
            ):
                first = account.update_notice(w.env, env_vars)
                second = account.update_notice(w.env, env_vars)
                with patch.object(account.os, "getsid", return_value=222):
                    third = account.update_notice(w.env, env_vars)
        self.assertIn("9.9.9", first or "")
        self.assertIsNone(second)
        self.assertIn("9.9.9", third or "")

    def test_no_notice_when_up_to_date_or_disabled(self) -> None:
        with world() as w:
            w.env.version = "0.2.0"
            with patch.object(account, "fetch_latest", return_value="0.0.1"):
                self.assertIsNone(account.update_notice(w.env, {}))
            with patch.object(account, "fetch_latest", return_value="9.9.9"):
                self.assertIsNone(account.update_notice(w.env, {"BARGE_NO_UPDATE_CHECK": "1"}))

    def test_explicit_session_id_is_honoured(self) -> None:
        with world() as w:
            w.env.version = "0.2.0"
            env_vars = {"BARGE_SESSION_ID": "agent-7"}
            with patch.object(account, "fetch_latest", return_value="9.9.9"):
                self.assertIsNotNone(account.update_notice(w.env, env_vars))
                self.assertIsNone(account.update_notice(w.env, env_vars))

    def test_network_is_ok_when_the_api_replies_401(self) -> None:
        with world() as w:
            self.assertTrue(pypi.network_ok(w.env.transport))

    def test_network_is_down_when_offline(self) -> None:
        with world() as w:
            w.akash.faults.console_down = True
            self.assertFalse(pypi.network_ok(w.env.transport))

    def test_missing_key_does_not_blame_the_network(self) -> None:
        with world() as w, patch.object(read_doctor, "fetch_latest", return_value=None):
            result = read_doctor.doctor(w.env, "missing", w.env.budget(60))
        self.assertTrue(result.data["network"])
        self.assertFalse([step for step in result.next_steps if "cannot reach" in step])

    def test_update_notice_does_not_change_next_steps(self) -> None:
        with world() as w, patch.object(read_doctor, "fetch_latest", return_value="9.9.9"):
            result = read_doctor.doctor(w.env, "env", w.env.budget(60))
        self.assertTrue(result.data["update_available"])
        self.assertEqual("9.9.9", result.data["latest_version"])
        self.assertEqual(Kind.OK, result.kind)
        self.assertEqual((), result.next_steps)

    def test_opencode_layout_is_detected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "opencode"
            (root / "skills").mkdir(parents=True)
            written = account.skill_install(root, False)
            self.assertTrue((root / "skills" / "barge" / "SKILL.md").exists())
            self.assertIn("opencode", written.data)


class PricingTest(unittest.TestCase):
    def test_observed_bids(self) -> None:
        self.assertAlmostEqual(0.6312, RATES.usd_hr(1052), places=4)
        self.assertAlmostEqual(1.9446, RATES.usd_hr(3241), places=4)
        self.assertAlmostEqual(3.1980, RATES.usd_hr(5330), places=4)
        self.assertAlmostEqual(0.0018, RATES.usd_hr(3), places=4)

    def test_ceiling_round_trip(self) -> None:
        for rate in (0.05, 0.5, 1.0, 2.56):
            ceiling = RATES.uact_ceiling(rate)
            self.assertAlmostEqual(rate, RATES.usd_hr(ceiling), delta=0.002)

    def test_worst_case(self) -> None:
        attempt = AttemptCost(
            epoch=0,
            phase=BoxPhase.READY,
            uact_per_block=833.333333,
            leased_at=0.0,
            closed_at=None,
            runtime_deadline=3 * 3600,
        )
        run = RunCost(attempts=(attempt,), budget_usd=None, max_usd_hr=0.5)
        self.assertAlmostEqual(1.5, worst_case_spend(run, RATES, 3 * 3600), places=3)


class SDLParityTest(unittest.TestCase):
    def test_unpinned_gpu_uses_the_default_model_list(self) -> None:
        spec = BoxSpec()
        self.assertEqual(DEFAULT_GPU_MODELS, spec.gpu_models)
        text = render(spec, token="tok", run=None, uact_ceiling=1667, agent_source=b"AGENT\n")
        for model in DEFAULT_GPU_MODELS:
            self.assertIn(f"- model: {model}", text)
        self.assertIn("nvidia:", text)

    def test_any_resolves_to_live_nvidia_models(self) -> None:
        with world() as w:
            spec = BoxSpec(gpu_models=("any",))
            resolved = up._resolve_models(w.env, spec, w.env.budget(60))
            self.assertEqual(("rtx4090",), resolved.gpu_models)
            pinned = BoxSpec(gpu_models=("a100",))
            self.assertIs(pinned, up._resolve_models(w.env, pinned, w.env.budget(60)))


class StartingParityTest(unittest.TestCase):
    def test_record_shows_phase_provider_and_price_while_starting(self) -> None:
        with world() as w:
            record, _ = seed_leased(w, "starting", "1111111111111111", "9101")
            reader = w.env.reader()
            try:
                loaded = reader.run(record.run)
            finally:
                reader.close()
            assert loaded is not None and loaded.current is not None
            self.assertEqual("leased", loaded.current.phase.value)
            self.assertEqual("p1", loaded.current.provider)
            self.assertEqual(1000, loaded.current.uact)
            self.assertAlmostEqual(0.6, w.env.rates().usd_hr(loaded.current.uact))
            rows = local_rows([loaded], {}, {loaded.run: True}, w.env.rates(), w.clock.now())
            self.assertEqual("leased", rows[0].phase)
            self.assertIn("pid 4121", rows[0].owner)
            self.assertAlmostEqual(0.6, rows[0].usd_hr)

    def test_name_is_reusable_after_a_cancelled_start(self) -> None:
        import threading
        import time

        with world() as w:
            w.akash.faults.no_bids = True
            started = threading.Event()
            original = w.akash.send

            def slow(method: str, url: str, **kwargs: object) -> object:
                if method == "GET" and "/bids" in url:
                    started.set()
                    time.sleep(0.05)
                return original(method, url, **kwargs)

            errors: list[BaseException] = []

            def starter() -> None:
                try:
                    up.start_box(w.env, box_name("reuse"), CPU, w.env.budget(600))
                except BaseException as exc:
                    errors.append(exc)

            with patch.object(w.akash, "send", side_effect=slow):
                thread = threading.Thread(target=starter)
                thread.start()
                self.assertTrue(started.wait(5.0))
                down_result = down.down(w.env, box_name("reuse"), w.env.budget(600))
                thread.join(10.0)
            self.assertEqual(Kind.OK, down_result.kind)
            self.assertEqual(1, len(errors))
            self.assertIsInstance(errors[0], Cancelled)

            w.akash.faults.no_bids = False
            record = up.start_box(w.env, box_name("reuse"), CPU, w.env.budget(600))
            self.assertIsNotNone(record.ready)
            down.down(w.env, box_name("reuse"), w.env.budget(600))

    def test_receipt_shows_raw_price_and_who_paid(self) -> None:
        with world() as w:
            w.akash.faults.wallet_trial = True
            record = up.start_box(w.env, box_name("receipt"), CPU, w.env.budget(600))
            assert record.current is not None
            uact = record.current.uact
            result = read_boxes.receipt_of(w.env, box_name("receipt"), w.env.budget(60))
            self.assertEqual(uact, result.data["attempts"][0]["uact_per_block"])
            self.assertEqual(6.0, result.data["block_seconds"])
            self.assertEqual("trial", result.data["funding"])
            down.down(w.env, box_name("receipt"), w.env.budget(600))

    def test_unknown_funding_is_said_out_loud(self) -> None:
        record = RunRecord(
            run=run_id(install_id("3bcd11dfe76a0af2"), run_token("cfa72bf273e286b7")),
            name=box_name("unknown"),
            kind="box",
            spec=CPU,
            created=NOW - 60,
            deadline=NOW + 3600,
            owner=Owner(1, "", "h"),
            ended=NOW,
        )
        data = receipt(record, RATES, NOW, "unknown", [])
        stdout, _ = cli_render.human("receipt", ok(data))
        self.assertTrue(any("unknown" in line for line in stdout))
        self.assertTrue(any("did not say" in line for line in stdout))


class StateLedgerParityTest(unittest.TestCase):
    def test_round_trip_and_mode(self) -> None:
        with world() as w:
            record = new_record(w, "mode", "2222222222222222")
            reader = w.env.reader()
            try:
                found = reader.run(record.run)
            finally:
                reader.close()
            assert found is not None
            self.assertEqual("mode", found.name)
            path = Path(w.env.root) / "store.db"
            self.assertEqual("0o600", oct(path.stat().st_mode & 0o777))

    def test_bad_name(self) -> None:
        for bad in ("../x", "", "a b", "/abs"):
            with self.assertRaises(InvalidInput):
                box_name(bad)

    def test_stats(self) -> None:
        base = {
            "created": 1000.0,
            "ready_after_s": 120,
            "usd_hr": 0.5,
            "escrow_transferred_act": None,
        }
        rows = [
            {
                **base,
                "id": "a",
                "provider": "good",
                "gpu": "a100",
                "restarts": 0,
                "start_failed": False,
                "closed": 4600.0,
                "est_cost_usd": 0.5,
                "exit": 0,
            },
            {
                **base,
                "id": "b",
                "provider": "good",
                "gpu": "a100",
                "restarts": 1,
                "start_failed": False,
                "closed": 4600.0,
                "est_cost_usd": 0.5,
                "exit": 0,
            },
            {
                **base,
                "id": "c",
                "provider": "bad",
                "gpu": "a100",
                "restarts": 8,
                "start_failed": True,
                "closed": 1000.0,
                "est_cost_usd": 0.0,
                "exit": None,
            },
        ]
        stats = {s["provider"]: s for s in provider_stats(rows)}
        self.assertEqual(2, stats["good"]["boxes"])
        self.assertEqual(0.5, stats["good"]["restart_per_hour"])
        self.assertEqual(1, stats["bad"]["start_failed"])
        self.assertGreater(stats["good"]["start_rate"], stats["bad"]["start_rate"])


class TagParityTest(unittest.TestCase):
    def test_placement_name_carries_the_run_id(self) -> None:
        install = install_id("3bcd11dfe76a0af2")
        run = run_id(install, run_token("cfa72bf273e286b7"))
        self.assertEqual("dcloud-3bcd11dfe76a0af2-cfa72bf273e286b7", placement_name(run))
        self.assertEqual("dcloud", placement_name(None))

    def test_redacted_quote_is_unknown(self) -> None:
        tag = read_tag(
            "env:\n  - BARGE_RUN_ID=ac-secret://abc\n",
            install_id("3bcd11dfe76a0af2"),
        )
        self.assertIs(TagOwner.BARGE_UNKNOWN, tag.owner)

    def test_no_tag_at_all(self) -> None:
        tag = read_tag("env: []\n", install_id("3bcd11dfe76a0af2"))
        self.assertIs(TagOwner.NOT_BARGE, tag.owner)


class LifecycleParityTest(unittest.TestCase):
    def test_closed_while_locked_is_not_closed_locally(self) -> None:
        with world() as w:
            record = seed_ready(w, "lockclosed", "3333333333333333", "9201")
            w.akash.deployments["9201"] = Deployment("9201", "env: []\n", state="closed")
            lease = hold(w.env.root, record.run)
            assert lease is not None
            try:
                result = up.reconcile(w.env, w.env.budget(60), apply_changes=True)
                self.assertEqual([], result.freed)
                reader = w.env.reader()
                try:
                    still = reader.run(record.run)
                finally:
                    reader.close()
                assert still is not None
                self.assertIsNone(still.ended)
            finally:
                lease.release()
            result = up.reconcile(w.env, w.env.budget(60), apply_changes=True)
            self.assertIn("lockclosed", result.freed)

    def test_only_the_cancel_flag_stops_a_starter(self) -> None:
        with world() as w:
            record = new_record(w, "cancelme", "4444444444444444")
            reader = w.env.reader()
            try:
                loaded = reader.run(record.run)
            finally:
                reader.close()
            assert loaded is not None
            starter = up.Starter(w.env, loaded, w.env.rates(), w.env.budget(60), w.clock.now())
            starter.stop_check(0)
            owner = Owner(os.getpid(), "", "h")
            with w.env.writer().write_tx() as tx:
                tx.request_cancel(
                    record.run,
                    CancelInfo(owner.pid, owner.host, w.clock.now(), "down"),
                )
            with self.assertRaises(Cancelled):
                starter.stop_check(0)


class InventoryParityTest(unittest.TestCase):
    def test_record_closed_on_akash_is_freed_not_shown(self) -> None:
        with world() as w:
            record = seed_ready(w, "old", "5555555555555555", "9301")
            w.akash.deployments["9301"] = Deployment("9301", "env: []\n", state="closed")
            result = up.reconcile(w.env, w.env.budget(60), apply_changes=True)
            self.assertIn("old", result.freed)
            reader = w.env.reader()
            try:
                found = reader.run(record.run)
            finally:
                reader.close()
            assert found is not None
            self.assertIsNotNone(found.ended)

    def test_starting_box_names_its_process_or_says_it_is_gone(self) -> None:
        with world() as w:
            first = new_record(w, "a", "6666666666666666")
            second = new_record(w, "b", "7777777777777777")
            rows = local_rows(
                [first, second],
                {},
                {first.run: True, second.run: False},
                RATES,
                w.clock.now(),
            )
            owners = {r.name: r.owner for r in rows}
            self.assertIn("this machine, pid 4121", owners["a"])
            self.assertEqual("this machine, starting process is gone", owners["b"])

    def test_spend_so_far_uses_the_lease_time(self) -> None:
        with world() as w:
            record, _ = seed_leased(w, "spend", "8888888888888888", "9302")
            reader = w.env.reader()
            try:
                loaded = reader.run(record.run)
            finally:
                reader.close()
            assert loaded is not None
            rows = local_rows([loaded], {}, {}, RATES, w.clock.now())
            self.assertAlmostEqual(0.6, rows[0].spent_usd, places=3)


class InvariantParityTest(unittest.TestCase):
    def test_every_backend_implements_the_whole_protocol(self) -> None:
        from barge.surfaces.handlers import HANDLERS
        from barge.surfaces.registry import COMMAND_REGISTRY

        self.assertEqual(set(COMMAND_REGISTRY) - {"mcp"}, set(HANDLERS))


if __name__ == "__main__":
    unittest.main()
