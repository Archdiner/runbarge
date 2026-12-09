import os
import tempfile
import time
import unittest
from pathlib import Path

from fakes import Box

from barge.akash.clock import SystemClock
from barge.akash.transport import RequestsTransport, Response
from barge.kernel.budget import ExecutionBudget
from barge.kernel.ids import job_name, rel_remote_path
from barge.kernel.state import JobEvent, JobPhase, job_event_from_report, job_transition
from barge.remote.agent import Agent, BadRequest
from barge.remote.client import AgentError, BoxClient, idempotency_key
from barge.remote.staging import local_target


def budget(seconds: float = 30) -> ExecutionBudget:
    clock = SystemClock()
    return ExecutionBudget(deadline=clock.now() + seconds, clock=clock)


def outcome(info: dict) -> JobPhase:
    return job_transition(JobPhase.RUNNING, job_event_from_report(info["state"], info["exit"]))


class Flaky:
    def __init__(self, fail: int) -> None:
        self.real = RequestsTransport()
        self.fail = fail
        self.failed = 0

    def send(self, method, url, **kw):
        if method == "GET" and "/f/" in url and self.failed < self.fail:
            self.failed += 1
            return Response(503, b"")
        return self.real.send(method, url, **kw)


class AgentTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.box = Box(self.dir / "w", self.dir / "runtime", "tok", "inst:run")
        self.box.start(fresh_boot=True)
        self.client = BoxClient(RequestsTransport(), self.box.url, "tok")

    def tearDown(self):
        self.box.stop()
        self.box.kill_jobs()
        self.tmp.cleanup()

    def restart_agent_only(self):
        self.box.stop()
        self.box.start(fresh_boot=False)
        self.client = BoxClient(RequestsTransport(), self.box.url, "tok")

    def restart_container(self):
        self.box.stop()
        self.box.kill_jobs()
        self.box.start(fresh_boot=True)
        self.client = BoxClient(RequestsTransport(), self.box.url, "tok")

    def run_job(self, name, cmd, resume=False):
        return self.client.run(
            job_name(name), cmd, resume, idempotency_key("inst:run", name, cmd), budget()
        )

    def wait_done(self, name, timeout=20):
        deadline = time.time() + timeout
        while time.time() < deadline:
            info = self.client.job(job_name(name), budget())
            if info is not None and not info["running"]:
                return info
            time.sleep(0.05)
        raise AssertionError("job did not finish")

    def wait_file(self, name):
        deadline = time.time() + 10
        while time.time() < deadline and not (self.box.root / name).exists():
            time.sleep(0.05)

    def test_health(self):
        health = self.client.health(budget())
        self.assertEqual(1, health.boots)
        self.assertRegex(health.boot_id, r"^[0-9a-f]{16}$")

    def test_bad_token_is_403(self):
        with self.assertRaises(AgentError) as ctx:
            BoxClient(RequestsTransport(), self.box.url, "wrong").health(budget())
        self.assertEqual(403, ctx.exception.status)

    def test_path_escape_is_blocked(self):
        with self.assertRaises(AgentError):
            self.client.listing("../../etc", budget(), 10)

    def test_put_get_sizes_and_checksums(self):
        for size in (0, 1, 999_999, 1_000_001, 3_500_000):
            with self.subTest(size=size):
                local = self.dir / f"src-{size}.bin"
                data = os.urandom(size)
                local.write_bytes(data)
                remote = rel_remote_path(f"up/{size}.bin")
                self.assertEqual(size, self.client.put(local, remote, budget()))
                back = self.dir / f"back-{size}.bin"
                self.assertEqual(
                    size, self.client.get_file(remote, size, local_target(str(back)), budget())
                )
                self.assertEqual(data, back.read_bytes())

    def test_job_exit_code_and_log(self):
        self.run_job("e", "echo hello-from-box; exit 7")
        info = self.wait_done("e")
        self.assertEqual(7, info["exit"])
        self.assertIn("hello-from-box", info["log"])

    def test_nonzero_exit_is_failed(self):
        self.run_job("j", "exit 7")
        self.assertIs(JobPhase.FAILED, outcome(self.wait_done("j")))

    def test_exit_zero_is_success(self):
        self.run_job("j", "true")
        info = self.wait_done("j")
        self.assertIs(JobPhase.SUCCEEDED, outcome(info))
        self.assertEqual(0, info["exit"])

    def test_kill(self):
        self.run_job("k", "sleep 30")
        time.sleep(0.3)
        self.client.kill(job_name("k"), budget())
        self.assertEqual("killed", self.wait_done("k")["state"])
        again = self.client.kill(job_name("k"), budget())
        self.assertEqual("killed", again["state"], "kill after the end is a no-op")

    def test_unknown_job(self):
        self.assertIsNone(self.client.job(job_name("nope"), budget()))

    def test_repeated_run_executes_once(self):
        for _ in range(3):
            self.run_job("once", "echo run >> once.txt")
        self.wait_done("once")
        self.assertEqual(1, len((self.box.root / "once.txt").read_text().splitlines()))

    def test_same_name_with_another_command_is_refused(self):
        self.run_job("n", "sleep 5")
        with self.assertRaises(AgentError) as ctx:
            self.run_job("n", "sleep 6")
        self.assertEqual(409, ctx.exception.status)

    def test_restart_changes_boot_id_and_boots(self):
        before = self.client.health(budget())
        self.restart_container()
        after = self.client.health(budget())
        self.assertNotEqual(before.boot_id, after.boot_id)
        self.assertEqual(before.boots + 1, after.boots)

    def test_autorun_resumes_after_restart(self):
        self.run_job("r", "echo run >> runs.txt; sleep 5", resume=True)
        self.wait_file("runs.txt")
        self.restart_agent_only()
        time.sleep(0.5)
        info = self.client.job(job_name("r"), budget())
        self.assertEqual("running", info["state"], "a live pid survives an agent-only restart")
        self.assertNotIn("resuming job", info["log"])
        self.assertEqual(1, len((self.box.root / "runs.txt").read_text().splitlines()))

    def test_resume_after_restart_progresses(self):
        self.run_job("r", "echo run >> runs.txt; sleep 30", resume=True)
        self.wait_file("runs.txt")
        self.restart_container()
        deadline = time.time() + 10
        while (
            time.time() < deadline
            and len((self.box.root / "runs.txt").read_text().splitlines()) < 2
        ):
            time.sleep(0.05)
        info = self.client.job(job_name("r"), budget())
        self.assertEqual("running", info["state"])
        self.assertGreaterEqual(info["restarts"], 1)
        self.assertIn("resuming job", info["log"])

    def test_restart_without_state_is_lost(self):
        self.run_job("j", "sleep 30")
        self.restart_container()
        info = self.client.job(job_name("j"), budget())
        self.assertEqual("lost", info["state"])
        self.assertIs(JobPhase.LOST, outcome(info))

    def test_persisted_volume_does_not_resume_another_boxes_job(self):
        self.run_job("r", "sleep 30", resume=True)
        self.box.stop()
        self.box.kill_jobs()
        self.box.run = "inst:other"
        self.box.start(fresh_boot=True)
        jobs = BoxClient(RequestsTransport(), self.box.url, "tok").jobs(budget())
        self.assertNotIn("r", jobs)

    def test_sh_timeout_path(self):
        out = self.client.sh("echo hi", 10, budget())
        self.assertEqual(0, out["code"])
        self.assertEqual("hi", out["out"].strip())

    def test_listing_reports_truncation(self):
        for i in range(5):
            (self.box.root / f"f{i}").write_text("x")
        listing = self.client.listing("", budget(), 3)
        self.assertEqual((3, 5, True), (len(listing.entries), listing.total, listing.truncated))

    def test_download_retries_503_without_partial_file(self):
        local = self.dir / "src"
        data = os.urandom(500_000)
        local.write_bytes(data)
        self.client.put(local, rel_remote_path("x"), budget())
        flaky = Flaky(2)
        dest = self.dir / "out"
        BoxClient(flaky, self.box.url, "tok").get_file(
            rel_remote_path("x"), len(data), local_target(str(dest)), budget()
        )
        self.assertEqual(2, flaky.failed)
        self.assertEqual(data, dest.read_bytes())
        self.assertEqual([], [p.name for p in self.dir.iterdir() if "part" in p.name])


class PathTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.agent = Agent(self.tmp.name + "/w", "tok", self.tmp.name + "/rt")

    def tearDown(self):
        self.tmp.cleanup()

    def test_relative_and_prefixed(self):
        self.assertEqual(self.agent.path("a/b"), self.agent.path("/w/a/b"))
        self.assertEqual(self.agent.root, self.agent.path("", allow_root=True))
        self.assertEqual(self.agent.root, self.agent.path(".", allow_root=True))

    def test_escape_is_rejected(self):
        for bad in ("../x", "../../etc/passwd", "a/../../x", "a\x00b"):
            with self.assertRaises(BadRequest):
                self.agent.path(bad)

    def test_box_root_cannot_be_written(self):
        with self.assertRaises(BadRequest):
            self.agent.path("")


class JobReducerTest(unittest.TestCase):
    def test_box_closed_loses_a_live_job_but_not_a_finished_one(self):
        self.assertIs(JobPhase.LOST, job_transition(JobPhase.RUNNING, JobEvent.BOX_CLOSED))
        self.assertIs(JobPhase.SUCCEEDED, job_transition(JobPhase.SUCCEEDED, JobEvent.BOX_CLOSED))
