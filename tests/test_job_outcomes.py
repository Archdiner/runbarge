import os
import shutil
import tempfile
import time
import unittest
from unittest import mock

import requests
from base import SRC, AgentProcess  # noqa: F401

from barge.core.decisions import OutcomeKind, job_outcome


class JobOutcomeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.agent = AgentProcess(self.tmp.name)
        self.agent.start()
        self.agent.wait_ready()
        self.client = self.agent.client()

    def tearDown(self):
        self.agent.stop()
        self.tmp.cleanup()

    def wait_done(self, name, timeout=20):
        deadline = time.time() + timeout
        while time.time() < deadline:
            info = self.client.job(name)
            if not info.get("running"):
                return info
            time.sleep(0.1)
        raise AssertionError("job did not finish")

    def test_nonzero_exit_is_failed(self):
        self.client.run("j", "exit 7")
        info = self.wait_done("j")
        outcome = job_outcome(info)
        self.assertEqual(outcome.kind, OutcomeKind.FAILED)
        self.assertEqual(outcome.code, 7)
        self.assertFalse(outcome.succeeded)

    def test_exit_zero_is_success(self):
        self.client.run("j", "true")
        outcome = job_outcome(self.wait_done("j"))
        self.assertTrue(outcome.succeeded)
        self.assertEqual(outcome.code, 0)

    def test_restart_without_state_is_lost(self):
        self.client.run("j", "sleep 30")
        self.agent.stop()
        shutil.rmtree(self.tmp.name)
        os.makedirs(self.tmp.name, exist_ok=True)
        self.agent.start()
        self.agent.wait_ready()
        outcome = job_outcome(self.client.job("j"))
        self.assertEqual(outcome.kind, OutcomeKind.LOST)
        self.assertEqual(outcome.code, 3)

    def test_resume_after_restart_progresses(self):
        self.client.run("r", "echo run >> runs.txt; sleep 2", resume=True)
        deadline = time.time() + 10
        while time.time() < deadline and not os.path.exists(f"{self.tmp.name}/runs.txt"):
            time.sleep(0.1)
        self.agent.stop()
        self.agent.start()
        self.agent.wait_ready()
        deadline = time.time() + 15
        while time.time() < deadline:
            info = self.client.job("r")
            if "resuming job" in info.get("log", ""):
                break
            time.sleep(0.1)
        info = self.client.job("r")
        self.assertIn("resuming job", info.get("log", ""))
        self.assertGreaterEqual(info.get("restarts", 0), 1)
        self.client.kill("r")

    def test_download_retries_503_without_partial_file(self):
        local = os.path.join(self.tmp.name, "src")
        data = os.urandom(500_000)
        with open(local, "wb") as fh:
            fh.write(data)
        self.client.put(local, "x")
        dest = os.path.join(self.tmp.name, "out")
        real = requests.request
        calls = {"n": 0}

        def flaky(method, url, **kwargs):
            if method == "GET" and "/f/" in url and calls["n"] < 2:
                calls["n"] += 1
                return mock.Mock(status_code=503, text="")
            return real(method, url, **kwargs)

        with mock.patch("requests.request", side_effect=flaky):
            self.client.get("x", dest)
        self.assertEqual(calls["n"], 2)
        with open(dest, "rb") as fh:
            self.assertEqual(fh.read(), data)


if __name__ == "__main__":
    unittest.main()
