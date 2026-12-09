from __future__ import annotations

import contextlib
import io
import os
import re
import subprocess
import sys
import tomllib
import unittest
from pathlib import Path

from barge import __version__
from barge.surfaces.cli.main import ArgumentError, build_parser
from barge.surfaces.handlers import job_command
from barge.workflows.write.skill import SKILL

ROOT = Path(__file__).resolve().parents[1]


class IncidentLogTest(unittest.TestCase):
    def test_every_fixed_incident_names_a_test_that_exists(self) -> None:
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
    def test_fakes_kills_agents_and_jobs_at_exit(self) -> None:
        script = (
            "import sys, tempfile\n"
            "from pathlib import Path\n"
            f"sys.path[:0] = [{str(ROOT / 'tests')!r}, {str(ROOT / 'src')!r}]\n"
            "from fakes import Box\n"
            "from barge.akash.transport import RequestsTransport\n"
            "from barge.kernel.budget import ExecutionBudget\n"
            "from barge.akash.clock import SystemClock\n"
            "from barge.kernel.ids import job_name\n"
            "from barge.remote.client import BoxClient, idempotency_key\n"
            "tmp = Path(tempfile.mkdtemp())\n"
            "b = Box(tmp / 'w', tmp / 'rt', 'tok', 'inst:run')\n"
            "b.start(fresh_boot=True)\n"
            "c = BoxClient(RequestsTransport(), b.url, 'tok')\n"
            "budget = ExecutionBudget(SystemClock().now() + 30, SystemClock())\n"
            "key = idempotency_key('r', 's', 'c')\n"
            "ans = c.run(job_name('sleeper'), 'sleep 60', False, key, budget)\n"
            "print(ans['pid'], flush=True)\n"
            "raise SystemExit(1)\n"
        )
        out = subprocess.run(
            [sys.executable, "-c", script], capture_output=True, text=True, timeout=60
        )
        pids = [int(p) for p in out.stdout.split()]
        self.assertEqual(1, len(pids), out.stderr)
        for pid in pids:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                continue
            os.kill(pid, 9)
            self.fail(f"job process {pid} outlived the test process")


class RunCommandTest(unittest.TestCase):
    def test_one_argument_is_a_shell_line_and_several_are_argv(self) -> None:
        self.assertEqual("echo a && echo b", job_command(["echo a && echo b"]))
        self.assertEqual("python -c 'print(1)'", job_command(["python", "-c", "print(1)"]))


class ProjectTest(unittest.TestCase):
    def test_version_matches_the_package(self) -> None:
        data = tomllib.loads((ROOT / "pyproject.toml").read_text())
        self.assertEqual(data["project"]["version"], __version__)

    def test_project_urls_point_at_the_real_repo(self) -> None:
        data = tomllib.loads((ROOT / "pyproject.toml").read_text())
        urls = data["project"]["urls"]
        for name, url in urls.items():
            self.assertNotIn("Archdiner/barge", url, name)
        self.assertIn("Archdiner/runbarge", urls["Homepage"])
        self.assertIn("Archdiner/runbarge", urls["Repository"])

    def test_docs_never_use_the_box_agent_port(self) -> None:
        agent = (ROOT / "src" / "barge" / "remote" / "agent.py").read_text()
        self.assertIn('BOX_PORT", "8000"', agent)
        docs = {
            "README.md": (ROOT / "README.md").read_text(),
            "SKILL.md": (ROOT / "SKILL.md").read_text(),
            "site/docs.md": (ROOT / "site" / "docs.md").read_text(),
            "site/docs/index.html": (ROOT / "site" / "docs" / "index.html").read_text(),
            "installed skill": SKILL,
        }
        for name, text in docs.items():
            self.assertNotIn("localhost:8000", text, name)
            self.assertNotIn("--port 8000", text, name)

    def test_user_facing_text_has_no_em_dashes(self) -> None:
        files = [
            ROOT / "README.md",
            ROOT / "SKILL.md",
            ROOT / "CHANGELOG.md",
            ROOT / "site" / "index.html",
            ROOT / "site" / "index.md",
            ROOT / "site" / "llms.txt",
            ROOT / "site" / "docs.md",
            ROOT / "site" / "docs" / "index.html",
            ROOT / "docs" / "setup.md",
            ROOT / "docs" / "GUARANTEES.md",
            ROOT / "docs" / "AUDIT.md",
        ]
        for path in files:
            if path.exists():
                self.assertNotIn("\u2014", path.read_text(), str(path))

    def test_jobs_name_is_optional_but_other_verbs_require_it(self) -> None:
        parser = build_parser()
        self.assertIsNone(parser.parse_args(["jobs"]).name)
        self.assertEqual(parser.parse_args(["jobs", "exp1"]).name, "exp1")
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(ArgumentError):
            parser.parse_args(["status"])

    def test_config_example_has_exact_key_parity_with_parser(self) -> None:
        import ast
        import re
        from pathlib import Path

        from barge.kernel.settings import CONFIG_FILE_KEYS, FILE_NUMBERS, parse_settings

        example_path = ROOT / "config.example.toml"
        raw = example_path.read_text(encoding="utf-8")
        # Active entries must parse cleanly as valid TOML.
        active = tomllib.loads(raw)
        # Uncommenting example key lines must also parse cleanly and round-trip.
        commented_kv = re.compile(r"^#\s*([a-z][a-z0-9_]*\s*=.*)$")
        uncommented_lines = [
            match.group(1) if (match := commented_kv.match(line)) else line
            for line in raw.splitlines()
        ]
        all_example = tomllib.loads("\n".join(uncommented_lines))
        parsed = parse_settings(all_example, {}, Path("/tmp/barge-test-state"))
        self.assertEqual(parsed.state_dir, Path("~/.local/share/barge").expanduser())
        self.assertEqual(parsed.budget_usd_per_day, 10.0)
        self.assertEqual(parsed.poll_s, 10.0)
        self.assertNotIn("chunk_bytes", all_example)
        self.assertNotIn("download_chunk_bytes", all_example)
        self.assertTrue(set(active).issubset(set(all_example)))
        # Every key in config.example.toml must match the live config parser 1-to-1.
        self.assertEqual(set(all_example), set(CONFIG_FILE_KEYS))

        # Verify via AST that no undocumented key is read by settings.py or store/config.py.
        parser_keys: set[str] = set(FILE_NUMBERS)
        for rel in ("src/barge/kernel/settings.py", "src/barge/store/config.py"):
            tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "get"
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                ):
                    key = node.args[0].value
                    if (
                        isinstance(node.func.value, ast.Name) and node.func.value.id == "file_data"
                    ) or (
                        isinstance(node.func.value, ast.Call)
                        and isinstance(node.func.value.func, ast.Attribute)
                        and node.func.value.func.attr == "load"
                    ):
                        parser_keys.add(key)
        self.assertEqual(parser_keys, set(CONFIG_FILE_KEYS))
        self.assertEqual(set(all_example), parser_keys)


class ArchitectureTest(unittest.TestCase):
    def test_architectural_linter_passes(self) -> None:
        script = str(ROOT / "scripts" / "lint.py")
        res = subprocess.run([sys.executable, script], capture_output=True, text=True, timeout=30)
        self.assertEqual(0, res.returncode, res.stdout + res.stderr)


if __name__ == "__main__":
    unittest.main()
