import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import requests

from barge.kernel.sdl import boot_script, boot_verdict
from barge.surfaces.bootstrap import agent_source

TOOLS = ("mkdir", "base64", "sleep", "cat", "ln", "sh", "bash", "rm", "dirname", "mv", "printf")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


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
        env = {
            "PATH": str(bin_dir),
            "BOX_TOKEN": "tok",
            "BOX_PORT": str(self.port),
            "BOX_ROOT": str(self.root / "w"),
            "BOX_RUNTIME": str(self.root / "runtime"),
        }
        if setup:
            env["BOX_SETUP"] = setup
        if venv:
            env["VIRTUAL_ENV"] = venv
        proc = subprocess.Popen(
            ["/bin/sh", "-c", boot_script(agent_source())],
            env=env,
            cwd=self.root,
            stderr=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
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
        health = self.healthy()
        self.assertIsNotNone(health, "agent must start when only python3 exists")
        self.assertEqual("barge", health["agent"])
        self.assertRegex(health["boot_id"], r"^[0-9a-f]{16}$")

    def test_python_only_in_a_venv_off_path_boots(self):
        venv = self.root / "venv"
        (venv / "bin").mkdir(parents=True)
        os.symlink(sys.executable, venv / "bin" / "python")
        self.boot(path_dir(self.root, ()), venv=str(venv))
        self.assertIsNotNone(self.healthy(), "agent must find a venv python that is not on PATH")

    def test_common_venv_locations_are_probed(self):
        script = boot_script(b"x")
        for place in ("/opt/venv", "/app/.venv", "/opt/conda"):
            self.assertIn(place, script)
        self.assertNotIn("$(", script, "kubernetes rewrites $(NAME) in container args")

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
        self.boot(bin_dir, f"ln -s {sys.executable} {bin_dir}/python3")
        health = self.healthy()
        self.assertIsNotNone(health, "setup that installs python must let the agent start")
        self.assertIsNone(health["setup"], "setup already ran before the agent; not run twice")


class BootVerdictTest(unittest.TestCase):
    def test_no_verdict_while_the_container_is_not_running(self):
        self.assertEqual("", boot_verdict(None, 10_000, 180))

    def test_no_verdict_inside_the_grace_period(self):
        self.assertEqual("", boot_verdict(100, 279, 180))

    def test_verdict_blames_the_image_after_the_grace_period(self):
        self.assertIn("image is the problem, not the provider", boot_verdict(100, 281, 180))

    def test_boot_verdict_names_a_setup_command(self):
        self.assertIn(
            '--setup "apt-get update && apt-get install -y python3"', boot_verdict(0, 999, 180)
        )
