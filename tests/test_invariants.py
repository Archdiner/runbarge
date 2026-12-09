import contextlib
import io
import tempfile
import tomllib
import unittest
from pathlib import Path

from base import SRC  # noqa: F401

from barge import __version__, onboarding
from barge.backends import akash as akash_mod
from barge.backends.akash import AkashBackend
from barge.backends.base import DEFAULT_GPU_MODELS, BoxSpec
from barge.cli import build_parser
from barge.config import Config

ROOT = Path(__file__).resolve().parents[1]


class IncidentLogTest(unittest.TestCase):
    def test_every_fixed_incident_names_a_test_that_exists(self):
        import re

        log = (ROOT / "docs" / "INCIDENTS.md").read_text()
        rows = dict(re.findall(r"^\| (\d+) \|.*\| ([a-z, ]+) \|$", log, re.M))
        sections = dict(re.findall(r"^## (\d+)\. .*?\n(.*?)(?=^## |\Z)", log, re.M | re.S))
        self.assertEqual(set(rows), set(sections), "index and sections disagree")
        tests = "".join(p.read_text() for p in (ROOT / "tests").glob("test_*.py"))
        for num, status in rows.items():
            if not status.startswith("fixed"):
                continue
            named = re.findall(r"`((?:test_|[A-Z])\w+(?:\.py)?)`", sections[num])
            self.assertTrue(named, f"incident {num} is fixed but names no test")
            for name in named:
                found = f"def {name}" in tests or f"class {name}" in tests
                self.assertTrue(found or (ROOT / "tests" / name).exists(), f"{num}: {name}")


class AgentLeakTest(unittest.TestCase):
    def test_base_kills_agents_at_exit(self):
        import os
        import subprocess
        import sys
        import time

        script = (
            "import sys, tempfile\n"
            f"sys.path[:0] = [{str(ROOT / 'tests')!r}, {str(ROOT / 'src')!r}]\n"
            "from base import AgentProcess\n"
            "from barge.backends.fake import FakeBackend\n"
            "from barge.backends.base import BoxSpec\n"
            "a = AgentProcess(tempfile.mkdtemp()); a.start(); a.wait_ready()\n"
            "f = FakeBackend(); h = f.create(BoxSpec(gpus=0, max_usd_hr=0.05))\n"
            "print(a.proc.pid, f.procs[h.dseq].pid, flush=True)\n"
            "raise SystemExit(1)\n"
        )
        out = subprocess.run(
            [sys.executable, "-c", script], capture_output=True, text=True, timeout=60
        )
        pids = [int(p) for p in out.stdout.split()]
        self.assertEqual(2, len(pids), out.stderr)
        time.sleep(0.5)
        for pid in pids:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                continue
            os.kill(pid, 9)
            self.fail(f"agent {pid} outlived the test process")


class RunCommandTest(unittest.TestCase):
    def test_one_argument_is_a_shell_line_and_several_are_argv(self):
        from barge.cli import job_command

        self.assertEqual("echo a && echo b", job_command(["echo a && echo b"]))
        self.assertEqual("python -c 'print(1)'", job_command(["python", "-c", "print(1)"]))


class BackendContractTest(unittest.TestCase):
    def test_every_backend_implements_the_whole_protocol(self):
        from barge.backends.base import Backend
        from barge.backends.fake import FakeBackend
        from barge.sim.account import SimBackend

        wanted = {n for n in vars(Backend) if not n.startswith("_") and n != "name"}
        for impl in (AkashBackend, FakeBackend, SimBackend):
            missing = {n for n in wanted if not callable(getattr(impl, n, None))}
            self.assertEqual(set(), missing, impl.__name__)


class ProjectTest(unittest.TestCase):
    def test_version_matches_the_package(self):
        data = tomllib.loads((ROOT / "pyproject.toml").read_text())
        self.assertEqual(data["project"]["version"], __version__)

    def test_project_urls_point_at_the_real_repo(self):
        data = tomllib.loads((ROOT / "pyproject.toml").read_text())
        urls = data["project"]["urls"]
        for name, url in urls.items():
            self.assertNotIn("Archdiner/barge", url, name)
        self.assertIn("Archdiner/runbarge", urls["Homepage"])
        self.assertIn("Archdiner/runbarge", urls["Repository"])

    def test_docs_never_use_the_box_agent_port(self):
        agent = (ROOT / "src" / "barge" / "box" / "agent.py").read_text()
        self.assertIn('BOX_PORT", "8000"', agent)
        docs = {
            "README.md": (ROOT / "README.md").read_text(),
            "SKILL.md": (ROOT / "SKILL.md").read_text(),
            "installed skill": onboarding.SKILL,
        }
        for name, text in docs.items():
            self.assertNotIn("localhost:8000", text, name)
            self.assertNotIn("--port 8000", text, name)

    def test_user_facing_text_has_no_em_dashes(self):
        files = [
            ROOT / "README.md",
            ROOT / "SKILL.md",
            ROOT / "site" / "index.html",
            ROOT / "docs" / "setup.md",
            ROOT / "docs" / "GUARANTEES.md",
        ]
        for path in files:
            self.assertNotIn("\u2014", path.read_text(), str(path))

    def test_jobs_name_is_optional_but_other_verbs_require_it(self):
        parser = build_parser()
        self.assertIsNone(parser.parse_args(["jobs"]).name)
        self.assertEqual(parser.parse_args(["jobs", "exp1"]).name, "exp1")
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parser.parse_args(["status"])


class SDLInvariantTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.agent = Path(self.tmp.name) / "agent.py"
        self.agent.write_text("AGENT\n")
        self.old = akash_mod.AGENT
        akash_mod.AGENT = self.agent
        self.backend = AkashBackend(Config(api_key="x"), api_key="x")

    def tearDown(self):
        akash_mod.AGENT = self.old
        self.tmp.cleanup()

    def test_every_gpu_sdl_has_a_vendor_and_a_model(self):
        for models in (["any"], [], DEFAULT_GPU_MODELS, ["a100"]):
            sdl = self.backend.sdl(BoxSpec(gpu_models=models), "tok")
            self.assertIn("nvidia:", sdl, models)
            self.assertIn("- model:", sdl, models)
            self.assertNotIn("nvidia: []", sdl, models)


if __name__ == "__main__":
    unittest.main()
