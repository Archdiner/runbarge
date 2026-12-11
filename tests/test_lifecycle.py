from __future__ import annotations

import json
import threading
import time
import unittest
from unittest.mock import patch

from fakes import KEY, world

from barge.kernel.accounting import BlockTime, Rates
from barge.kernel.ids import box_name, job_name, run_id, run_token
from barge.kernel.inventory import CHAIN_MISSING, foreign_rows, local_rows
from barge.kernel.outcome import (
    BootFailed,
    BoxUnreachable,
    BudgetExceeded,
    Cancelled,
    CloseUnconfirmed,
    DownloadFailed,
    JobFailed,
    JobLost,
    Kind,
    NoOffer,
    NotFound,
    SetupFailed,
)
from barge.kernel.records import AttemptUpdate, Owner, RunRecord
from barge.kernel.spec import BoxSpec
from barge.kernel.state import BoxEvent, BoxPhase
from barge.kernel.tags import read_tag
from barge.workflows.attach import attach
from barge.workflows.read import boxes as read_boxes
from barge.workflows.read import doctor as read_doctor
from barge.workflows.read import remote as read_remote
from barge.workflows.write import account, down, fleet, jobs, transfer, up

CPU = BoxSpec(gpus=0, cpu=1, mem="1Gi", disk="2Gi", hours=1, max_usd_hr=0.05)
GPU = BoxSpec(
    gpu_models=("rtx4090",), gpus=1, cpu=4, mem="16Gi", disk="20Gi", hours=1, max_usd_hr=1.0
)


class LifecycleHappyPathTest(unittest.TestCase):
    def test_full_box_lifecycle_and_canary_clean(self) -> None:
        with world() as w:
            rec = up.start_box(w.env, box_name("exp1"), GPU, w.env.budget(600))
            assert rec.ready is not None
            self.assertEqual(1, len(w.akash.active()))

            # Own box is never listed as someone else's.
            listed = read_boxes.ls(w.env, w.env.budget(60))
            self.assertEqual(Kind.OK, listed.kind)
            self.assertEqual(1, listed.data["ours_open"])
            self.assertEqual([], listed.data["untracked_active_dseq"])
            self.assertEqual("this machine", listed.data["boxes"][0]["owner"])

            # Put, files, sh, exec, wait, get.
            src = w.root / "input.txt"
            src.write_text("hello barge")
            put_res = transfer.put(
                w.env, box_name("exp1"), str(src), "in/input.txt", w.env.budget(60)
            )
            self.assertEqual(Kind.OK, put_res.kind)

            files_res = read_remote.files(w.env, box_name("exp1"), "", w.env.budget(60))
            self.assertEqual(Kind.OK, files_res.kind)
            self.assertIn("in/input.txt", [e["path"] for e in files_res.data["entries"]])

            sh_res = transfer.sh(
                w.env, box_name("exp1"), "cat in/input.txt", 10.0, w.env.budget(60)
            )
            self.assertEqual("hello barge", sh_res.data["out"])

            jobs.exec_job(
                w.env,
                box_name("exp1"),
                job_name("train"),
                "mkdir -p out && cp in/input.txt out/result.txt && echo done",
                False,
                w.env.budget(60),
            )
            dest = w.root / "out_dir"
            wait_res = jobs.wait(
                w.env,
                box_name("exp1"),
                job_name("train"),
                [f"out:{dest}"],
                True,
                0.2,
                5.0,
                w.env.budget(600),
            )
            self.assertEqual(Kind.OK, wait_res.kind)
            self.assertEqual("hello barge", (dest / "result.txt").read_text())
            self.assertEqual([], w.akash.active())

            # Canary confirms zero unexpected or active deployments.
            can = read_boxes.canary(w.env, w.env.budget(60))
            self.assertEqual(Kind.OK, can.kind)
            self.assertEqual(0, can.data["active"])
            self.assertEqual(0, can.data["ours"])

            # Ledger has the ended lease.
            led = read_boxes.ledger(w.env, False)
            self.assertEqual(1, len(led.data["rows"]))
            prov = read_boxes.ledger(w.env, True)
            self.assertEqual(1, len(prov.data["providers"]))

    def test_ready_box_reports_phases_in_order(self) -> None:
        with world() as w:
            up.start_box(w.env, box_name("p"), GPU, w.env.budget(600))
            joined = "\n".join(w.said)
            self.assertIn("collecting offers", joined)
            self.assertIn("leased ", joined)
            self.assertIn("booting:", joined)
            self.assertIn("ready after", joined)
            down.down(w.env, box_name("p"), w.env.budget(600))

    def test_one_shot_run_and_cleanup_on_failure(self) -> None:
        with world() as w:
            src = w.root / "a.txt"
            src.write_text("payload")
            out = w.root / "b.txt"
            res = fleet.run(
                w.env,
                box_name("oneshot"),
                GPU,
                [f"{src}:a.txt"],
                "cp a.txt b.txt",
                [f"b.txt:{out}"],
                False,
                0.2,
                5.0,
                w.env.budget(600),
            )
            self.assertEqual(Kind.OK, res.kind)
            self.assertEqual("payload", out.read_text())
            self.assertEqual([], w.akash.active())

            with self.assertRaises(JobFailed) as ctx:
                fleet.run(
                    w.env,
                    box_name("failing"),
                    GPU,
                    [],
                    "exit 7",
                    [],
                    False,
                    0.2,
                    5.0,
                    w.env.budget(600),
                )
            self.assertEqual(7, ctx.exception.data["job_exit"])
            self.assertEqual([], w.akash.active())


class OwnershipAndFaultTest(unittest.TestCase):
    def test_intent_is_on_disk_before_create_is_called(self) -> None:
        with world() as w:
            seen_intent = False
            orig_send = w.akash.send

            def spy(method, url, **kwargs):
                nonlocal seen_intent
                if method == "POST" and url.endswith("/deployments"):
                    reader = w.env.reader()
                    try:
                        live = reader.live_box(box_name("pre"))
                        seen_intent = live is not None and live.current is not None
                    finally:
                        reader.close()
                return orig_send(method, url, **kwargs)

            with patch.object(w.akash, "send", side_effect=spy):
                up.start_box(w.env, box_name("pre"), GPU, w.env.budget(600))
            self.assertTrue(seen_intent)
            down.down(w.env, box_name("pre"), w.env.budget(600))

    def test_post_ambiguous_recovers_by_placement_tag_without_retrying_post(self) -> None:
        with world() as w:
            w.akash.faults.post_ambiguous = True
            rec = up.start_box(w.env, box_name("ambig"), GPU, w.env.budget(600))
            assert rec.ready is not None
            posts = [c for c in w.akash.calls if c == ("POST", "/deployments")]
            self.assertEqual(1, len(posts))
            down.down(w.env, box_name("ambig"), w.env.budget(600))

    def test_provider_404_and_console_404_never_close_local_record(self) -> None:
        with world() as w:
            rec = up.start_box(w.env, box_name("p404"), GPU, w.env.budget(600))
            assert rec.ready is not None
            w.akash.faults.provider_404 = True
            with self.assertRaises(BoxUnreachable):
                read_remote.job(w.env, box_name("p404"), job_name("j"), 100, w.env.budget(30))
            reader = w.env.reader()
            try:
                live = reader.live_box(box_name("p404"))
                self.assertIsNotNone(live)
                assert live is not None and live.ready is not None
                self.assertEqual(BoxPhase.READY, live.ready.phase)
            finally:
                reader.close()

            # 404 after DELETE is CloseUnconfirmed, never fake success.
            w.akash.faults.close_missing = True
            with self.assertRaises(CloseUnconfirmed):
                down.down(w.env, box_name("p404"), w.env.budget(600))
            reader = w.env.reader()
            try:
                still = reader.live_box(box_name("p404"))
                self.assertIsNotNone(still)
                assert still is not None and still.current is not None
                self.assertEqual(BoxPhase.CLOSE_UNCONFIRMED, still.current.phase)
            finally:
                reader.close()

            # Canary conservation law: ours + unexpected + closed_but_active == active.
            can = read_boxes.canary(w.env, w.env.budget(60))
            self.assertEqual(0, can.data["active"])
            self.assertEqual(0, can.data["ours"])
            self.assertEqual(1, can.data["ours_unconfirmed"])

    def test_close_stuck_returns_close_unconfirmed_and_canary_flags_it(self) -> None:
        with world() as w:
            up.start_box(w.env, box_name("stuck"), GPU, w.env.budget(600))
            w.akash.faults.close_stuck = True
            with self.assertRaises(CloseUnconfirmed):
                down.down(w.env, box_name("stuck"), w.env.budget(600))
            w.akash.faults.close_stuck = False
            res = down.down(w.env, box_name("stuck"), w.env.budget(600))
            self.assertEqual(Kind.OK, res.kind)
            self.assertEqual([], w.akash.active())

    def test_unknown_tag_is_reported_not_closed(self) -> None:
        with world() as w:
            # Foreign install + legacy redacted deployment without placement tag.
            from fakes import Deployment

            w.akash.deployments["9001"] = Deployment(
                "9001",
                "env:\n  - BARGE_RUN_ID=ac-secret://x\nprofiles:\n  placement:\n    dcloud:\n",
            )
            w.akash.deployments["9002"] = Deployment(
                "9002",
                "env:\n  - BARGE_RUN_ID=ac-secret://x\nprofiles:\n  placement:\n"
                "    dcloud-0000000000000001-aaaaaaaaaaaaaaaa:\n",
            )
            res = fleet.gc(w.env, True, w.env.budget(60))
            self.assertEqual(Kind.OK, res.kind)
            self.assertIn("9001", res.data["unknown_owner"])
            self.assertEqual(1, len(res.data["foreign"]))
            self.assertEqual("active", w.akash.deployments["9001"].state)
            self.assertEqual("active", w.akash.deployments["9002"].state)

            listed = read_boxes.ls(w.env, w.env.budget(60))
            owners = {b["dseq"]: b["owner"] for b in listed.data["boxes"]}
            self.assertEqual("barge, owner unknown", owners["9001"])
            self.assertEqual("another barge install", owners["9002"])

            can = read_boxes.canary(w.env, w.env.budget(60))
            self.assertEqual(Kind.UNEXPECTED_SPEND, can.kind)
            self.assertEqual(2, len(can.data["unexpected"]))

    def test_own_box_is_never_listed_as_someone_elses(self) -> None:
        rates = Rates(BlockTime(6.0, "configured"), 1.0)
        with world() as w:
            rec = RunRecord(
                run=run_id(w.env.installation, run_token("1234567890abcdef")),
                name=box_name("mine"),
                kind="box",
                spec=CPU,
                created=100.0,
                deadline=3700.0,
                owner=Owner(1, "", "h"),
            )
            with w.env.writer().write_tx() as tx:
                tx.create_run(rec)
                epoch = tx.add_attempt(rec.run, 100.0, 3700.0)
                tx.apply(rec.run, epoch, BoxEvent.POST_SENT)
                tx.apply(
                    rec.run,
                    epoch,
                    BoxEvent.DEPLOYMENT_CREATED,
                    AttemptUpdate(dseq=w.akash.next_dseq.__str__()),
                )
            reader = w.env.reader()
            try:
                loaded = reader.live_runs()
            finally:
                reader.close()
            cur = loaded[0].current
            assert cur is not None and cur.dseq is not None
            rows = local_rows(loaded, {cur.dseq: "active"}, {rec.run: True}, rates, 110.0)
            self.assertEqual(1, len(rows))
            self.assertIn("this machine", rows[0].owner)
            foreign = foreign_rows({cur.dseq: read_tag("env: []", w.env.installation)}, {cur.dseq})
            self.assertEqual([], foreign)

    def test_other_deployments_are_labelled_by_their_tag(self) -> None:
        with world() as w:
            tags = {
                "100": read_tag("env:\n  - BARGE_RUN_ID=ac-secret://x\n", w.env.installation),
                "101": read_tag("env: []\n", w.env.installation),
                "102": read_tag(
                    f"env:\n  - BARGE_RUN_ID={w.env.installation}:aaaaaaaaaaaaaaaa\n",
                    w.env.installation,
                ),
            }
            rows = foreign_rows(tags, set())
            by_dseq = {r.dseq: r.owner for r in rows}
            self.assertEqual("barge, owner unknown", by_dseq["100"])
            self.assertEqual("not barge", by_dseq["101"])
            self.assertEqual("this barge install, no local record", by_dseq["102"])

    def test_missing_is_not_closed(self) -> None:
        rates = Rates(BlockTime(6.0, "configured"), 1.0)
        with world() as w:
            rec = up.start_box(w.env, box_name("miss"), GPU, w.env.budget(600))
            assert rec.ready is not None and rec.ready.dseq is not None
            rows = local_rows(
                [rec], {rec.ready.dseq: CHAIN_MISSING}, {rec.run: False}, rates, 100.0
            )
            self.assertEqual(CHAIN_MISSING, rows[0].chain)
            self.assertEqual("ready", rows[0].phase)
            self.assertNotIn("closed", rows[0].note)
            down.down(w.env, box_name("miss"), w.env.budget(600))


class StartingCancelAndFailoverTest(unittest.TestCase):
    def test_boot_failure_blames_image_and_does_not_retry(self) -> None:
        with world() as w:
            w.akash.faults.silent_agent = True
            with self.assertRaises(BootFailed) as ctx:
                up.start_box(w.env, box_name("badimg"), GPU, w.env.budget(600))
            self.assertIn("image is the problem", ctx.exception.message)
            # Only one deployment attempt (no failover to second provider).
            self.assertEqual(1, len(w.akash.deployments))
            self.assertEqual([], w.akash.active())
            rows = read_boxes.ledger(w.env, False).data["rows"]
            self.assertEqual(1, len(rows))
            self.assertEqual("image", rows[0]["cause"])

    def test_provider_failover_denies_first_provider_and_records_both_attempts(self) -> None:
        with world() as w:
            w.akash.faults.no_uri_providers.add(w.akash.providers[0].address)
            rec = up.start_box(w.env, box_name("failover"), GPU, w.env.budget(600))
            assert rec.ready is not None
            self.assertEqual(w.akash.providers[1].address, rec.ready.provider)
            self.assertEqual(2, len(rec.attempts))
            self.assertEqual(BoxPhase.CLOSED, rec.attempts[0].phase)
            self.assertEqual(BoxPhase.READY, rec.attempts[1].phase)
            res = down.down(w.env, box_name("failover"), w.env.budget(600))
            self.assertEqual(2, len(res.data["attempts"]))
            self.assertEqual([], w.akash.active())

    def test_successful_setup_shows_its_output_and_failed_setup_closes(self) -> None:
        with world() as w:
            ok_spec = BoxSpec(
                gpu_models=("rtx4090",),
                gpus=1,
                hours=1,
                max_usd_hr=1.0,
                setup="echo line one && echo line two",
            )
            up.start_box(w.env, box_name("setupok"), ok_spec, w.env.budget(600))
            joined = "\n".join(w.said)
            self.assertIn("setup finished", joined)
            self.assertIn("line two", joined)
            down.down(w.env, box_name("setupok"), w.env.budget(600))

            bad_spec = BoxSpec(
                gpu_models=("rtx4090",),
                gpus=1,
                hours=1,
                max_usd_hr=1.0,
                setup="echo broken && exit 3",
            )
            with self.assertRaises(SetupFailed) as ctx:
                up.start_box(w.env, box_name("setupbad"), bad_spec, w.env.budget(600))
            self.assertIn("exited 3", ctx.exception.message)
            self.assertEqual([], w.akash.active())

    def test_down_on_a_starting_box_closes_it_and_stops_the_starter(self) -> None:
        with world() as w:
            w.akash.faults.no_bids = True
            started_event = threading.Event()
            orig_send = w.akash.send

            def slow_bids(method, url, **kwargs):
                if method == "GET" and "/bids" in url:
                    started_event.set()
                    time.sleep(0.05)
                return orig_send(method, url, **kwargs)

            err_box: list[BaseException] = []

            def starter() -> None:
                try:
                    up.start_box(w.env, box_name("canc"), GPU, w.env.budget(600))
                except BaseException as exc:
                    err_box.append(exc)

            with patch.object(w.akash, "send", side_effect=slow_bids):
                t = threading.Thread(target=starter)
                t.start()
                self.assertTrue(started_event.wait(5.0))
                down_res = down.down(w.env, box_name("canc"), w.env.budget(600))
                t.join(10.0)
            self.assertEqual(Kind.OK, down_res.kind)
            self.assertEqual(1, len(err_box))
            self.assertIsInstance(err_box[0], Cancelled)
            self.assertIn("barge down", str(err_box[0]))
            self.assertIn("pid ", str(err_box[0]))
            self.assertEqual([], w.akash.active())

    def test_closed_starting_box_reports_closed(self) -> None:
        with world() as w:
            rec = RunRecord(
                run=run_id(w.env.installation, run_token("abcdef1234567890")),
                name=box_name("job1"),
                kind="box",
                spec=GPU,
                created=100.0,
                deadline=3700.0,
                owner=Owner(999999, "old", "other-host"),
            )
            with w.env.writer().write_tx() as tx:
                tx.create_run(rec)
                epoch = tx.add_attempt(rec.run, 100.0, 3700.0)
                tx.apply(rec.run, epoch, BoxEvent.CANCEL)
                tx.end_run(rec.run, 105.0, "closed while starting")

            st = read_boxes.status(w.env, box_name("job1"), w.env.budget(60))
            self.assertEqual(Kind.OK, st.kind)
            self.assertEqual("abandoned", st.data["state"])
            self.assertEqual("closed while starting", st.data["note"])

            again = down.down(w.env, box_name("job1"), w.env.budget(60))
            self.assertEqual(Kind.OK, again.kind)
            self.assertTrue(again.data["already"])
            self.assertIn("already closed", again.message)

    def test_dead_starter_is_named_by_status(self) -> None:
        with world() as w:
            rec = RunRecord(
                run=run_id(w.env.installation, run_token("1122334455667788")),
                name=box_name("dead"),
                kind="box",
                spec=GPU,
                created=100.0,
                deadline=3700.0,
                owner=Owner(999999, "definitely-dead", ""),
            )
            with w.env.writer().write_tx() as tx:
                tx.create_run(rec)
                tx.add_attempt(rec.run, 100.0, 3700.0)
            st = read_boxes.status(w.env, box_name("dead"), w.env.budget(60))
            self.assertEqual(Kind.OK, st.kind)
            self.assertFalse(st.data["process_alive"])
            self.assertTrue(any("starter is gone" in s for s in st.next_steps))
            # Verify JSON serialization does not clash with reserved key "next".
            doc = st.to_json()
            self.assertIn("starter is gone", doc["next"][0])

    def test_same_name_rents_once(self) -> None:
        with world() as w:
            barrier = threading.Barrier(2)
            results: list[RunRecord] = []
            errors: list[BaseException] = []

            def opener() -> None:
                try:
                    barrier.wait(5)
                    results.append(up.start_box(w.env, box_name("same"), GPU, w.env.budget(600)))
                except BaseException as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=opener) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(20)
            self.assertEqual([], errors)
            self.assertEqual(2, len(results))
            self.assertEqual(1, len(w.akash.deployments))
            down.down(w.env, box_name("same"), w.env.budget(600))


class MoneyBudgetAndReceiptTest(unittest.TestCase):
    def test_budget_error_names_the_fix(self) -> None:
        with world() as w:
            tight = BoxSpec(
                gpu_models=("rtx4090",),
                gpus=1,
                hours=1,
                max_usd_hr=1.0,
                budget_usd=0.01,
            )
            with self.assertRaises(BudgetExceeded) as ctx:
                up.start_box(w.env, box_name("tight"), tight, w.env.budget(600))
            self.assertIn("raise --budget", ctx.exception.message)
            self.assertEqual({}, w.akash.deployments)

    def test_daily_budget_and_pilot_gate(self) -> None:
        with world(budget_usd_per_day=0.5) as w:
            problem = up.daily_budget_problem(w.env, GPU, False)
            self.assertIsNotNone(problem)
            assert problem is not None
            self.assertIn("daily budget", problem)

        with world(require_pilot=True) as w:
            big = BoxSpec(gpu_models=("rtx4090",), gpus=1, hours=3, max_usd_hr=1.0)
            problem = up.daily_budget_problem(w.env, big, True)
            self.assertIsNotNone(problem)
            assert problem is not None
            self.assertIn("require_pilot", problem)

    def test_receipt_reports_funding_from_wallet(self) -> None:
        with world() as w:
            w.akash.faults.wallet_trial = True
            up.start_box(w.env, box_name("trialbox"), GPU, w.env.budget(600))
            rec_out = read_boxes.receipt_of(w.env, box_name("trialbox"), w.env.budget(60))
            self.assertEqual("trial", rec_out.data["funding"])
            down.down(w.env, box_name("trialbox"), w.env.budget(600))

    def test_cost_single_box_and_account_summary(self) -> None:
        with world() as w:
            rec = up.start_box(w.env, box_name("cbox"), GPU, w.env.budget(600))
            assert rec.ready is not None and rec.ready.dseq is not None
            w.akash.faults.spend_by_dseq[rec.ready.dseq] = 0.042
            one = read_boxes.cost(w.env, box_name("cbox"), w.env.budget(60))
            self.assertEqual(Kind.OK, one.kind)
            self.assertEqual("cbox", one.data["name"])
            down.down(w.env, box_name("cbox"), w.env.budget(600))

            summary = read_boxes.cost(w.env, None, w.env.budget(60))
            self.assertEqual(Kind.OK, summary.kind)
            self.assertIn("today_usd", summary.data)
            self.assertEqual(0.042, summary.data["items"][0]["actual_usd"])

    def test_quote_shows_bids_and_closes_cleanly(self) -> None:
        with world() as w:
            res = fleet.quote(w.env, GPU, w.env.budget(600))
            self.assertEqual(Kind.OK, res.kind)
            self.assertEqual(2, len(res.data["bids"]))
            self.assertEqual([], w.akash.active())

            w.akash.faults.no_bids = True
            with self.assertRaises(NoOffer):
                fleet.quote(w.env, GPU, w.env.budget(600))
            self.assertEqual([], w.akash.active())


class FilesJobsAndErrorsTest(unittest.TestCase):
    def test_get_names_the_missing_file(self) -> None:
        with world() as w:
            up.start_box(w.env, box_name("gbox"), GPU, w.env.budget(600))
            with self.assertRaises(NotFound) as ctx:
                transfer.get(w.env, box_name("gbox"), "missing.bin", None, w.env.budget(60))
            self.assertIn("missing.bin", ctx.exception.message)
            self.assertIn("barge files gbox", ctx.exception.next_steps)
            down.down(w.env, box_name("gbox"), w.env.budget(600))

    def test_wait_says_which_job_failed_and_with_what(self) -> None:
        with world() as w:
            up.start_box(w.env, box_name("wbox"), GPU, w.env.budget(600))
            jobs.exec_job(
                w.env, box_name("wbox"), job_name("bad"), "exit 9", False, w.env.budget(60)
            )
            with self.assertRaises(JobFailed) as ctx:
                jobs.wait(
                    w.env, box_name("wbox"), job_name("bad"), [], False, 0.2, 5.0, w.env.budget(60)
                )
            self.assertIn("job bad failed with exit 9", ctx.exception.message)
            down.down(w.env, box_name("wbox"), w.env.budget(600))

    def test_jobs_returns_partial_inventory_when_box_unreachable(self) -> None:
        with world() as w:
            up.start_box(w.env, box_name("ubox"), GPU, w.env.budget(600))
            w.akash.faults.provider_404 = True
            res = read_remote.jobs(w.env, None, w.env.budget(60))
            self.assertEqual(Kind.PARTIAL_INVENTORY, res.kind)
            self.assertEqual(1, len(res.data["unreachable_boxes"]))
            w.akash.faults.provider_404 = False
            down.down(w.env, box_name("ubox"), w.env.budget(600))

    def test_directory_get_is_atomic_and_refuses_truncation(self) -> None:
        with world() as w:
            rec = up.start_box(w.env, box_name("dirbox"), GPU, w.env.budget(600))
            assert rec.ready is not None and rec.ready.dseq is not None
            box = w.akash.deployments[rec.ready.dseq].box
            assert box is not None
            (box.root / "out").mkdir(parents=True)
            (box.root / "out" / "a.txt").write_text("alpha")
            (box.root / "out" / "b.txt").write_text("beta")
            dest = w.root / "fetched"
            dest.mkdir()
            (dest / "keep.txt").write_text("original")

            res = transfer.get(w.env, box_name("dirbox"), "out", str(dest), w.env.budget(60))
            self.assertEqual(2, res.data["files"])
            self.assertEqual("alpha", (dest / "a.txt").read_text())
            self.assertFalse((dest / "keep.txt").exists())

            # Refuses truncated directory listing without touching existing destination.
            attached = attach(w.env, box_name("dirbox"))
            with (
                patch.object(
                    attached.client,
                    "listing",
                    return_value=type(
                        "L", (), {"entries": (), "total": 99999, "truncated": True}
                    )(),
                ),
                self.assertRaises(DownloadFailed),
            ):
                transfer.get_one(w.env, attached, "out", str(dest), w.env.budget(60))
            self.assertEqual("alpha", (dest / "a.txt").read_text())
            down.down(w.env, box_name("dirbox"), w.env.budget(600))

    def test_restart_without_resume_reports_job_lost(self) -> None:
        with world() as w:
            rec = up.start_box(w.env, box_name("rbox"), GPU, w.env.budget(600))
            assert rec.ready is not None and rec.ready.dseq is not None
            jobs.exec_job(
                w.env, box_name("rbox"), job_name("long"), "sleep 60", False, w.env.budget(60)
            )
            w.akash.restart_container(rec.ready.dseq)
            with self.assertRaises(JobLost):
                jobs.wait(
                    w.env, box_name("rbox"), job_name("long"), [], False, 0.2, 5.0, w.env.budget(60)
                )
            down.down(w.env, box_name("rbox"), w.env.budget(600))


class OnboardingWorkflowTest(unittest.TestCase):
    def test_doctor_login_skill_update_notice_and_uninstall(self) -> None:
        with world() as w:
            doc = read_doctor.doctor(w.env, "AKASH_API_KEY", w.env.budget(60))
            self.assertEqual(Kind.OK, doc.kind)
            self.assertTrue(doc.data["key_valid"])
            self.assertEqual(0, doc.data["ours"])

            log = account.login(w.env, KEY, True, w.env.budget(60))
            self.assertEqual(Kind.OK, log.kind)
            self.assertTrue(log.data["valid"])

            sk_root = w.root / "proj"
            sk_root.mkdir()
            sk = account.skill_install(sk_root, False)
            self.assertEqual(Kind.OK, sk.kind)
            self.assertTrue((sk_root / ".claude" / "skills" / "barge" / "SKILL.md").exists())
            self.assertTrue((sk_root / "AGENTS.md").exists())

            # Update notice deduplicates per session.
            (w.env.root / account.UPDATE_CACHE).write_text(
                json.dumps({"version": "9.9.9", "checked": w.clock.now()})
            )
            env_vars = {"BARGE_SESSION_ID": "sess-1"}
            first = account.update_notice(w.env, env_vars)
            second = account.update_notice(w.env, env_vars)
            self.assertIsNotNone(first)
            self.assertIsNone(second)
            self.assertIsNone(account.update_notice(w.env, {"BARGE_NO_UPDATE_CHECK": "1"}))

            with patch("barge.store.config.delete_keyring_key", return_value=True):
                un = account.uninstall(w.env.root, True)
            self.assertEqual(Kind.OK, un.kind)
            self.assertTrue(un.data["state_removed"])
            self.assertFalse(w.env.root.exists())

    def test_stale_create_unknown_single_and_multi_attempt_gc_and_doctor(self) -> None:
        with world() as w:
            old_t = w.clock.now() - 3600.0
            single = RunRecord(
                run=run_id(w.env.installation, run_token("1111111111111111")),
                name=box_name("stale-single"),
                kind="box",
                spec=CPU,
                created=old_t,
                deadline=old_t + 3600.0,
                owner=Owner(999991, "", "h"),
            )
            multi = RunRecord(
                run=run_id(w.env.installation, run_token("2222222222222222")),
                name=box_name("stale-multi"),
                kind="box",
                spec=CPU,
                created=old_t,
                deadline=old_t + 3600.0,
                owner=Owner(999992, "", "h"),
            )
            with w.env.writer().write_tx() as tx:
                tx.create_run(single)
                ep0 = tx.add_attempt(single.run, old_t, old_t + 3600.0)
                tx.apply(single.run, ep0, BoxEvent.POST_SENT)
                tx.apply(single.run, ep0, BoxEvent.POST_AMBIGUOUS)

                tx.create_run(multi)
                m0 = tx.add_attempt(multi.run, old_t, old_t + 3600.0)
                tx.apply(multi.run, m0, BoxEvent.POST_SENT)
                tx.apply(multi.run, m0, BoxEvent.POST_AMBIGUOUS)
            with w.env.writer().write_tx() as tx:
                tx.conn.execute(
                    "INSERT INTO attempts "
                    "(run_id, epoch, phase, chain, provider_obs, created, runtime_deadline) "
                    "VALUES (?, 1, 'abandoned', 'unknown', 'unseen', ?, ?)",
                    (multi.run, old_t + 10.0, old_t + 3600.0),
                )

            doc = read_doctor.doctor(w.env, "AKASH_API_KEY", w.env.budget(60))
            self.assertEqual(Kind.PARTIAL_INVENTORY, doc.kind)
            self.assertEqual({"stale-single", "stale-multi"}, set(doc.data["stale_starts"]))
            self.assertTrue(any("barge gc --yes" in step for step in doc.next_steps))

            listed = read_boxes.ls(w.env, w.env.budget(60))
            notes = {b["name"]: b["note"] for b in listed.data["boxes"]}
            self.assertIn("barge gc --yes", notes["stale-single"])

            dry = fleet.gc(w.env, False, w.env.budget(60))
            self.assertEqual({"stale-single", "stale-multi"}, set(dry.data["stale_starts"]))
            self.assertEqual([], dry.data["freed_names"])

            applied = fleet.gc(w.env, True, w.env.budget(60))
            self.assertEqual({"stale-single", "stale-multi"}, set(applied.data["freed_names"]))

            after_ls = read_boxes.ls(w.env, w.env.budget(60))
            self.assertEqual([], after_ls.data["boxes"])
            after_doc = read_doctor.doctor(w.env, "AKASH_API_KEY", w.env.budget(60))
            self.assertEqual(Kind.OK, after_doc.kind)
            self.assertEqual([], after_doc.data["stale_starts"])


if __name__ == "__main__":
    unittest.main()
