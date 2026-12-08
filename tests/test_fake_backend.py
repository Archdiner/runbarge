import os
import tempfile
import time
import unittest

from base import AgentProcess

from skygpu.box.client import BoxClient
from skygpu.errors import BoxError, JobLost


class FakeBackendTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.agent = AgentProcess(self.tmp.name)
        self.agent.start()
        self.agent.wait_ready()
        self.client = self.agent.client()

    def tearDown(self):
        self.agent.stop()
        self.tmp.cleanup()

    def path(self, name):
        return os.path.join(self.tmp.name, name)

    def test_health(self):
        health = self.client.health()
        self.assertTrue(health["ok"])
        self.assertEqual(health["boots"], 1)
        self.assertIn("boot_id", health)

    def test_bad_token_is_403(self):
        with self.assertRaises(BoxError) as ctx:
            BoxClient(self.agent.url, "wrong").health()
        self.assertEqual(ctx.exception.status, 403)

    def test_path_escape_is_blocked(self):
        with self.assertRaises(BoxError):
            self.client.files("../../etc")

    def test_put_get_sizes_and_checksums(self):
        for size in (0, 1, 999_999, 1_000_001, 3_500_000):
            with self.subTest(size=size):
                local = self.path(f"src-{size}.bin")
                data = os.urandom(size)
                with open(local, "wb") as fh:
                    fh.write(data)
                remote = f"up/{size}.bin"
                self.assertEqual(self.client.put(local, remote), size)
                back = self.path(f"back-{size}.bin")
                self.assertEqual(self.client.get(remote, back), size)
                with open(back, "rb") as fh:
                    self.assertEqual(fh.read(), data)

    def test_job_exit_code_and_log(self):
        self.client.run("e", "echo hello-from-box; exit 7")
        deadline = time.time() + 20
        while time.time() < deadline:
            info = self.client.job("e")
            if not info.get("running"):
                break
            time.sleep(0.1)
        self.assertEqual(info["exit"], 7)
        self.assertIn("hello-from-box", info.get("log", ""))

    def test_kill(self):
        self.client.run("k", "sleep 30")
        time.sleep(0.3)
        self.client.kill("k")
        deadline = time.time() + 10
        while time.time() < deadline:
            info = self.client.job("k")
            if not info.get("running"):
                break
            time.sleep(0.1)
        self.assertEqual(info["exit"], -15)

    def test_unknown_job(self):
        info = self.client.job("nope")
        self.assertTrue(info.get("unknown"))

    def test_restart_changes_boot_id_and_boots(self):
        before = self.client.health()
        self.agent.stop()
        self.agent.start()
        self.agent.wait_ready()
        after = self.client.health()
        self.assertNotEqual(before["boot_id"], after["boot_id"])
        self.assertEqual(after["boots"], before["boots"] + 1)

    def test_autorun_resumes_after_restart(self):
        self.client.run("r", "echo run >> runs.txt; sleep 5", resume=True)
        deadline = time.time() + 10
        while time.time() < deadline and not os.path.exists(self.path("runs.txt")):
            time.sleep(0.1)
        self.agent.stop()
        self.agent.start()
        self.agent.wait_ready()
        deadline = time.time() + 10
        while time.time() < deadline:
            info = self.client.job("r")
            if "resuming job" in info.get("log", ""):
                break
            time.sleep(0.1)
        info = self.client.job("r")
        self.assertIn("resuming job", info.get("log", ""))
        self.assertGreaterEqual(info.get("restarts", 0), 1)
        self.client.kill("r")

    def test_sh_timeout_path(self):
        out = self.client.sh("echo hi")
        self.assertEqual(out["code"], 0)
        self.assertEqual(out["out"].strip(), "hi")


if __name__ == "__main__":
    unittest.main()
