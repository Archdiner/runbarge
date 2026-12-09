import base64
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import requests
from base import AGENT, free_port

from barge.backends.akash import boot_script, boot_verdict
from barge.backends.fake import FakeBackend
from barge.config import Config
from barge.core.job import Box
from barge.core.state import State
from barge.errors import SetupFailed

TOOLS = ("mkdir", "base64", "sleep", "cat", "ln", "sh", "bash", "rm", "dirname")


def path_dir(root: Path, python_names: tuple[str, ...]) -> Path:
    bin_dir = root / "bin"
    bin_dir.mkdir()
    for tool in TOOLS:
        for base in ("/bin", "/usr/bin"):
            if os.path.exists(f"{base}/{tool}"):
                os.symlink(f"{base}/{tool}", bin_dir / tool)
                break
    for name in python_names:
        os.symlink(sys.executable, bin_dir / name)
    return bin_dir


class BootScriptTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.port = free_port()
        self.procs: list[subprocess.Popen] = []

    def tearDown(self):
        for proc in self.procs:
            proc.kill()
            proc.wait(timeout=5)
        self.tmp.cleanup()

    def boot(self, bin_dir: Path, setup: str = "", venv: str = "") -> subprocess.Popen:
        script = boot_script(base64.b64encode(AGENT.read_bytes()).decode())
        env = {
            "PATH": str(bin_dir),
            "BOX_TOKEN": "tok",
            "BOX_PORT": str(self.port),
            "BOX_ROOT": str(self.root / "w"),
        }
        if setup:
            env["BOX_SETUP"] = setup
        if venv:
            env["VIRTUAL_ENV"] = venv
        proc = subprocess.Popen(
            ["/bin/sh", "-c", script], env=env, stderr=subprocess.PIPE, stdout=subprocess.DEVNULL
        )
        self.procs.append(proc)
        return proc

    def healthy(self, timeout: float = 15) -> dict | None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                resp = requests.get(
                    f"http://127.0.0.1:{self.port}/health",
                    headers={"X-Box-Token": "tok"},
                    timeout=1,
                )
                if resp.status_code == 200:
                    return resp.json()
            except requests.RequestException:
                pass
            time.sleep(0.1)
        return None

    def test_image_with_only_python3_boots(self):
        self.boot(path_dir(self.root, ("python3",)))
        self.assertIsNotNone(self.healthy(), "agent must start when only python3 exists")

    def test_python_only_in_a_venv_off_path_boots(self):
        venv = self.root / "venv"
        (venv / "bin").mkdir(parents=True)
        os.symlink(sys.executable, venv / "bin" / "python")
        self.boot(path_dir(self.root, ()), venv=str(venv))
        self.assertIsNotNone(self.healthy(), "agent must find a venv python that is not on PATH")

    def test_common_venv_locations_are_probed(self):
        script = boot_script("eA==")
        for place in ("/opt/venv", "/app/.venv", "/opt/conda"):
            self.assertIn(place, script)

    def test_image_without_python_stays_up_and_says_why(self):
        proc = self.boot(path_dir(self.root, ()))
        time.sleep(1.5)
        self.assertIsNone(proc.poll(), "container must not exit, or Akash restarts it forever")
        proc.kill()
        _, err = proc.communicate(timeout=5)
        self.procs.remove(proc)
        self.assertIn(b"no python3 or python", err)

    def test_setup_runs_first_when_python_is_missing(self):
        bin_dir = path_dir(self.root, ())
        setup = f"ln -s {sys.executable} {bin_dir}/python3"
        health = self.healthy() if self.boot(bin_dir, setup) else None
        self.assertIsNotNone(health, "setup that installs python must let the agent start")
        self.assertIsNone(health["setup"], "setup already ran before the agent; not run twice")


class BootVerdictTest(unittest.TestCase):
    def test_no_verdict_while_the_container_is_not_running(self):
        self.assertEqual("", boot_verdict(None, 10_000, 180))

    def test_no_verdict_inside_the_grace_period(self):
        self.assertEqual("", boot_verdict(100, 279, 180))

    def test_verdict_blames_the_image_after_the_grace_period(self):
        verdict = boot_verdict(100, 281, 180)
        self.assertIn("image is the problem, not the provider", verdict)


class SetupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Config(api_key="x", state_dir=Path(self.tmp.name) / "state")
        self.backend = FakeBackend(root=str(Path(self.tmp.name) / "box"))

    def tearDown(self):
        for name in list(self.backend.procs):
            from barge.backends.base import OwnedDeployment

            self.backend.close(OwnedDeployment("fake", "", name, "local"))
        self.tmp.cleanup()

    def test_failed_setup_closes_the_box_and_shows_its_output(self):
        box = Box("s1", cfg=self.cfg, backend=self.backend, gpus=0, setup="echo boom; exit 3")
        with self.assertRaises(SetupFailed) as ctx:
            box.open()
        self.assertIn("exited 3", str(ctx.exception))
        self.assertIn("boom", str(ctx.exception))
        self.assertEqual([], self.backend.list_active())
        self.assertTrue(State(self.cfg).load("s1").get("closed"))

    def test_good_setup_runs_before_open_returns(self):
        box = Box("s2", cfg=self.cfg, backend=self.backend, gpus=0, setup="echo ok > made.txt")
        with box:
            self.assertEqual("ok", box.sh("cat made.txt")["out"].strip())


if __name__ == "__main__":
    unittest.main()
