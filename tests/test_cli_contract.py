from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from fakes import FAST, KEY, FakeAkash, FakeClock, Provider

import barge
from barge.akash.transport import Response
from barge.kernel.outcome import EXIT_CODES, Kind, signal_exit
from barge.surfaces.registry import COMMAND_REGISTRY, mcp_tools
from barge.workflows.pypi import CONSOLE_PING, PYPI

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
TESTS = Path(__file__).resolve().parent
MAP_PATH = REPO / "FEATURE_MAP.json"
CHILD_CODE = (
    "import sys, test_cli_contract as harness; raise SystemExit(harness.child(sys.argv[1:]))"
)

SETTINGS_ENV = {
    "bid_wait_s": "BARGE_BID_WAIT_S",
    "bid_poll_s": "BARGE_BID_POLL_S",
    "poll_s": "BARGE_POLL_S",
    "close_verify_s": "BARGE_CLOSE_VERIFY_S",
    "agent_grace_s": "BARGE_AGENT_GRACE_S",
    "orphan_grace_s": "BARGE_ORPHAN_GRACE_S",
    "start_timeout_min": "BARGE_START_TIMEOUT_MIN",
    "gpu_start_timeout_min": "BARGE_GPU_START_TIMEOUT_MIN",
}

FAST_SETTINGS = {
    **FAST,
    "bid_wait_s": 1.0,
    "bid_poll_s": 0.25,
    "poll_s": 0.25,
    "close_verify_s": 2.0,
    "agent_grace_s": 0.5,
    "orphan_grace_s": 1.0,
    "start_timeout_min": 0.05,
    "gpu_start_timeout_min": 0.05,
}


class _FastClock:
    def __init__(self) -> None:
        self.extra = 0.0

    def now(self) -> float:
        return time.time() + self.extra

    def sleep(self, seconds: float) -> None:
        if seconds <= 0:
            return
        time.sleep(min(seconds * 0.002, 0.02))
        self.extra += seconds


class _OfflineTransport:
    def __init__(self) -> None:
        from barge.akash.transport import RequestsTransport

        self.inner = RequestsTransport()
        self.base = os.environ["BARGE_TEST_CONSOLE"]

    def send(
        self,
        method: str,
        url: str,
        *,
        timeout: float,
        headers: Any = None,
        json_body: Any = None,
        data: bytes | None = None,
    ) -> Response:
        if url == PYPI:
            body = json.dumps({"info": {"version": barge.__version__}}).encode()
            return Response(200, body, {"content-type": "application/json"})
        if url == CONSOLE_PING:
            url = self.base + "/deployments"
        if url.startswith(("http://127.0.0.1", "http://localhost")):
            return self.inner.send(
                method,
                url,
                timeout=min(timeout, 10.0),
                headers=headers,
                json_body=json_body,
                data=data,
            )
        return Response(503, b"offline")


def child(argv: list[str]) -> int:
    from barge.akash.console import Console
    from barge.surfaces import bootstrap
    from barge.surfaces.cli import main as cli_main

    base = os.environ["BARGE_TEST_CONSOLE"]
    Console.__init__.__defaults__ = (base,)
    real_make_env = bootstrap.make_env

    def make_env(
        say: Any,
        *,
        settings: Any = None,
        env_vars: Any = None,
        transport: Any = None,
        clock: Any = None,
        api_key: str | None = None,
    ) -> Any:
        return real_make_env(
            say,
            settings=settings,
            env_vars=env_vars,
            transport=transport or _OfflineTransport(),
            clock=clock or _FastClock(),
            api_key=api_key,
        )

    bootstrap.make_env = make_env
    return cli_main.main(argv)


class _ConsoleServer(ThreadingHTTPServer):
    daemon_threads = True


def _handler(akash: FakeAkash) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self._dispatch("GET")

        def do_POST(self) -> None:
            self._dispatch("POST")

        def do_DELETE(self) -> None:
            self._dispatch("DELETE")

        def do_PUT(self) -> None:
            self._dispatch("PUT")

        def _dispatch(self, method: str) -> None:
            length = int(self.headers.get("content-length") or 0)
            raw = self.rfile.read(length) if length else b""
            body = json.loads(raw) if raw else None
            if self.headers.get("x-api-key") != KEY:
                resp = Response(
                    401, b'{"message": "bad key"}', {"content-type": "application/json"}
                )
            else:
                with akash.lock:
                    resp = akash._console(method, self.path, body)
            self.send_response(resp.status)
            for name, value in resp.headers.items():
                self.send_header(name, str(value))
            self.send_header("Content-Length", str(len(resp.body)))
            self.end_headers()
            if resp.body:
                self.wfile.write(resp.body)

        def log_message(self, fmt: str, *args: object) -> None:
            return

    return Handler


class _VariantAkash(FakeAkash):
    def _bid(self, which: str, provider: Provider) -> dict[str, Any]:
        payload = super()._bid(which, provider)
        if ":" not in provider.gpu:
            return payload
        model, ram = provider.gpu.split(":", 1)
        resources = payload["bid"]["resources_offer"][0]["resources"]
        resources["gpu"]["attributes"] = [{"key": f"vendor/nvidia/model/{model}/ram/{ram}"}]
        return payload


class Harness:
    def __init__(
        self,
        *,
        akash_cls: type[FakeAkash] = FakeAkash,
        providers: list[Provider] | None = None,
    ) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="barge-cli-"))
        self.home = self.root / "home"
        self.home.mkdir(parents=True)
        self.state = self.root / "state"
        self.state.mkdir(parents=True)
        self.clock = FakeClock()
        self.akash = akash_cls(self.clock, self.root)
        if providers is not None:
            self.akash.providers = providers
        self.server = _ConsoleServer(("127.0.0.1", 0), _handler(self.akash))
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        (self.state / "update-check.json").write_text(
            json.dumps({"version": barge.__version__, "checked": time.time() + 10 * 86400})
        )
        self.env = self._env()

    def _env(self) -> dict[str, str]:
        blocked = {
            "AKASH_API_KEY",
            "AKASH_CANARY_API_KEY",
            "BARGE_LIVE",
            "BARGE_STATE_DIR",
            "PYTHONPATH",
        }
        env = {k: v for k, v in os.environ.items() if k not in blocked}
        env.update(
            {
                "HOME": str(self.home),
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "PYTHONPATH": os.pathsep.join([str(SRC), str(TESTS)]),
                "PYTHONUNBUFFERED": "1",
                "BARGE_TEST_CONSOLE": self.base,
                "BARGE_STATE_DIR": str(self.state),
                "AKASH_API_KEY": KEY,
                "AKASH_BLOCK_SECONDS": "6",
                "BARGE_NO_UPDATE_CHECK": "1",
            }
        )
        for name, env_name in SETTINGS_ENV.items():
            env[env_name] = str(FAST_SETTINGS[name])
        return env

    def run(self, *argv: str, timeout: float = 90.0) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-c", CHILD_CODE, *argv],
            cwd=str(self.root),
            env=self.env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )

    def run_json(
        self, *argv: str, expect: int | None = None, timeout: float = 90.0
    ) -> tuple[dict[str, Any], subprocess.CompletedProcess[str]]:
        verb, *rest = argv
        proc = self.run(verb, "--json", *rest, timeout=timeout)
        try:
            doc = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise AssertionError(
                f"barge {argv} did not emit one JSON document on stdout: {exc}\n"
                f"stdout={proc.stdout!r}\nstderr={proc.stderr!r}"
            ) from None
        if not isinstance(doc, dict):
            raise AssertionError(f"barge {argv} emitted a non-object JSON document: {doc!r}")
        if doc.get("exit_code") != proc.returncode:
            raise AssertionError(
                f"barge {argv}: exit_code {doc.get('exit_code')} != process {proc.returncode}\n"
                f"stdout={proc.stdout!r}\nstderr={proc.stderr!r}"
            )
        if expect is not None and proc.returncode != expect:
            raise AssertionError(
                f"barge {argv}: expected exit {expect}, got {proc.returncode}\n"
                f"stderr={proc.stderr!r}"
            )
        return doc, proc

    def active(self) -> list[Any]:
        return [d for d in self.akash.deployments.values() if d.state == "active"]

    def inject_active(self) -> None:
        body = {"data": {"sdl": 'version: "2.0"', "runtimeLimitHours": 1}}
        with self.akash.lock:
            self.akash._console("POST", "/deployments", body)

    def set_budget(self, name: str, budget: float) -> None:
        with sqlite3.connect(self.state / "store.db") as conn:
            row = conn.execute(
                "SELECT run_id, spec FROM runs WHERE name = ? AND ended IS NULL", (name,)
            ).fetchone()
            assert row is not None
            spec = json.loads(row[1])
            spec["budget_usd"] = budget
            conn.execute(
                "UPDATE runs SET spec = ? WHERE run_id = ?",
                (json.dumps(spec, sort_keys=True), row[0]),
            )

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.akash.shutdown()
        with contextlib.suppress(Exception):
            self.server.shutdown()
        with contextlib.suppress(Exception):
            self.server.server_close()
        shutil.rmtree(self.root, ignore_errors=True)


class CliContractBase(unittest.TestCase):
    def harness(self, **kwargs: Any) -> Harness:
        found = Harness(**kwargs)
        self.addCleanup(found.close)
        return found


class FeatureMapDriftTest(CliContractBase):
    def run_feature_map(self, flag: str) -> subprocess.CompletedProcess[str]:
        env = {k: v for k, v in os.environ.items() if k != "BARGE_STATE_DIR"}
        env["PYTHONPATH"] = str(SRC)
        return subprocess.run(
            [sys.executable, str(REPO / "scripts" / "feature_map.py"), flag],
            cwd=str(REPO),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def test_feature_map_is_current_and_mentions_only_real_verbs(self) -> None:
        proc = self.run_feature_map("--check")
        self.assertEqual(0, proc.returncode, proc.stdout + proc.stderr)

    def test_feature_map_matches_registry_mcp_and_exit_codes(self) -> None:
        payload = json.loads(MAP_PATH.read_text())
        self.assertEqual(barge.__version__, payload["version"])
        self.assertEqual(
            {kind.value: code for kind, code in EXIT_CODES.items()}, payload["exit_codes"]
        )
        self.assertEqual(set(COMMAND_REGISTRY), {c["verb"] for c in payload["commands"]})
        tools = {tool["name"]: tool for tool in mcp_tools()}
        self.assertEqual(set(tools), {tool["name"] for tool in payload["mcp_tools"]})
        for command in payload["commands"]:
            registered = COMMAND_REGISTRY[command["verb"]]
            self.assertEqual(registered.mcp, command["mcp_tool"])
            self.assertEqual(registered.rents, command["rents"])
            self.assertEqual([kind.value for kind in registered.outcomes], command["outcomes"])
            if command["mcp_tool"] is not None:
                self.assertIn(command["mcp_tool"], tools)


class JsonPurityLifecycleTest(CliContractBase):
    def test_every_verb_emits_one_json_document_and_a_real_exit_code(self) -> None:
        h = self.harness()
        payload = h.root / "payload.txt"
        payload.write_text("hello-cli")
        skill_root = h.root / "skillroot"
        skill_root.mkdir()
        got = h.root / "got.txt"

        doc, proc = h.run_json("up", "cli1", "--gpu", "rtx4090", "--max-usd-hr", "1.0")
        self.assertEqual("cli1", doc["id"])
        self.assertNotEqual("", proc.stderr.strip())
        self.assertIn("leased", proc.stderr)

        quote_doc, _ = h.run_json("quote", "--gpu", "rtx4090", "--max-usd-hr", "1.0")
        self.assertEqual(2, len(quote_doc["bids"]))

        put_doc, _ = h.run_json("put", "cli1", str(payload), "payload.txt")
        self.assertEqual("payload.txt", put_doc["path"])

        files_doc, _ = h.run_json("files", "cli1")
        self.assertIn("payload.txt", [entry["path"] for entry in files_doc["entries"]])

        sh_doc, _ = h.run_json("sh", "cli1", "cat payload.txt")
        self.assertEqual("hello-cli", sh_doc["out"])

        exec_doc, _ = h.run_json("exec", "cli1", "j1", "sleep 30")
        self.assertEqual("j1", exec_doc["job"])

        jobs_doc, _ = h.run_json("jobs")
        self.assertIn("cli1", jobs_doc["jobs"])

        named_doc, _ = h.run_json("jobs", "cli1")
        self.assertIn("cli1", named_doc["jobs"])

        job_doc, _ = h.run_json("job", "cli1", "j1")
        self.assertIn("state", job_doc)

        logs_doc, _ = h.run_json("logs", "cli1", "j1")
        self.assertIn("log", logs_doc)

        kill_doc, _ = h.run_json("kill", "cli1", "j1")
        self.assertIn("state", kill_doc)

        h.run_json("exec", "cli1", "jw", "true")
        wait_doc, _ = h.run_json("wait", "cli1", "jw", "--every", "0.1")
        self.assertEqual("jw", wait_doc["job"])

        status_doc, _ = h.run_json("status", "cli1")
        self.assertEqual("ready", status_doc["state"])
        self.assertEqual("answering", status_doc.get("agent"))

        cost_doc, _ = h.run_json("cost", "cli1")
        self.assertEqual("cli1", cost_doc["name"])

        total_doc, _ = h.run_json("cost")
        self.assertIn("today_usd", total_doc)

        receipt_doc, _ = h.run_json("receipt", "cli1")
        self.assertIn("cost_usd", receipt_doc)

        get_doc, _ = h.run_json("get", "cli1", "payload.txt", str(got))
        self.assertEqual(1, get_doc["files"])
        self.assertEqual("hello-cli", got.read_text())

        ls_doc, _ = h.run_json("ls")
        self.assertEqual(1, ls_doc["ours_open"])

        ledger_doc, _ = h.run_json("ledger")
        self.assertTrue(ledger_doc["rows"])

        canary_doc, _ = h.run_json("canary")
        self.assertEqual(1, canary_doc["active"])
        self.assertEqual(1, canary_doc["ours"])

        gc_doc, _ = h.run_json("gc")
        self.assertFalse(gc_doc["applied"])

        down_doc, _ = h.run_json("down", "cli1")
        self.assertTrue(down_doc["closed"])

        run_doc, _ = h.run_json(
            "run", "--name", "clirun", "--gpu", "rtx4090", "--max-usd-hr", "1.0", "--", "true"
        )
        self.assertIn("receipt", run_doc)

        doctor_doc, _ = h.run_json("doctor")
        self.assertTrue(doctor_doc["key_valid"])
        self.assertTrue(doctor_doc["network"])

        update_doc, _ = h.run_json("update", "--check")
        self.assertEqual(barge.__version__, update_doc["current"])
        self.assertFalse(update_doc["update_available"])

        skill_doc, _ = h.run_json("skill", "install", "--path", str(skill_root))
        self.assertIn("skill", skill_doc)

        uninstall_doc, _ = h.run_json("uninstall", expect=EXIT_CODES[Kind.INVALID_INPUT])
        self.assertEqual(Kind.INVALID_INPUT.value, uninstall_doc["outcome"])

        invalid_doc, _ = h.run_json("up", "cli2", expect=EXIT_CODES[Kind.INVALID_INPUT])
        self.assertEqual(Kind.INVALID_INPUT.value, invalid_doc["outcome"])

        final_doc, _ = h.run_json("ls")
        self.assertEqual(0, final_doc["ours_open"])
        self.assertEqual([], h.active())


class ExitCodeAndSignalTest(CliContractBase):
    def test_exit_codes_are_unique_and_cover_zero_through_fifteen(self) -> None:
        codes = list(EXIT_CODES.values())
        self.assertEqual(16, len(codes))
        self.assertEqual(list(range(16)), sorted(codes))
        self.assertEqual(16, len(set(codes)))

    def test_real_sigterm_returns_128_plus_signal_at_the_os_boundary(self) -> None:
        h = self.harness()
        h.run_json("up", "sig1", "--gpu", "rtx4090", "--max-usd-hr", "1.0")
        h.run_json("exec", "sig1", "slow", "sleep 300")
        proc = subprocess.Popen(
            [sys.executable, "-c", CHILD_CODE, "wait", "sig1", "slow", "--every", "1"],
            cwd=str(h.root),
            env=h.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            time.sleep(0.5)
            proc.send_signal(signal.SIGTERM)
            out, err = proc.communicate(timeout=30)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
        self.assertEqual(signal_exit(signal.SIGTERM), proc.returncode)
        self.assertEqual("", out)
        self.assertIn(f"signal {int(signal.SIGTERM)}", err)


class InventoryAndReadinessTest(CliContractBase):
    def test_jobs_reports_partial_inventory_when_a_box_is_unreachable(self) -> None:
        h = self.harness()
        h.run_json("up", "dead1", "--gpu", "rtx4090", "--max-usd-hr", "1.0")
        deployment = h.active()[0]
        assert deployment.box is not None
        deployment.box.stop()
        doc, _ = h.run_json("jobs", expect=EXIT_CODES[Kind.PARTIAL_INVENTORY])
        self.assertEqual(1, len(doc["unreachable_boxes"]))
        self.assertEqual("dead1", doc["unreachable_boxes"][0]["box"])
        h.run_json("down", "dead1")

    def test_up_never_returns_zero_before_health_answers_with_a_boot_id(self) -> None:
        bad = self.harness()
        bad.akash.faults.silent_agent = True
        doc, _ = bad.run_json(
            "up",
            "badimg",
            "--gpu",
            "rtx4090",
            "--max-usd-hr",
            "1.0",
            "--start-timeout",
            "0.6",
            "--retries",
            "0",
            expect=EXIT_CODES[Kind.START_FAILED],
        )
        self.assertIn("image is the problem", doc["message"])
        self.assertEqual([], bad.active())

        good = self.harness()
        up_doc, _ = good.run_json("up", "good1", "--gpu", "rtx4090", "--max-usd-hr", "1.0")
        self.assertIn("url", up_doc)
        status_doc, _ = good.run_json("status", "good1")
        self.assertEqual("answering", status_doc.get("agent"))
        good.run_json("down", "good1")


class VisibilityAndSpendTest(CliContractBase):
    def test_a100_ram_variants_are_visible_in_quote_and_dry_run_sdl(self) -> None:
        h = self.harness(
            akash_cls=_VariantAkash,
            providers=[
                Provider("akash1variant40aaaaaaaa", gpu="a100:40Gi"),
                Provider("akash1variant80bbbbbbbb", gpu="a100:80Gi"),
            ],
        )
        quote_doc, _ = h.run_json("quote", "--gpu", "a100", "--max-usd-hr", "1.0")
        variants = {(bid["gpu_model"], bid["ram_gi"]) for bid in quote_doc["bids"]}
        self.assertEqual({("a100", 40), ("a100", 80)}, variants)

        human = h.run("quote", "--gpu", "a100", "--max-usd-hr", "1.0")
        self.assertEqual(0, human.returncode, human.stderr)
        self.assertIn("a100 40Gi", human.stdout)
        self.assertIn("a100 80Gi", human.stdout)

        sdl_doc, _ = h.run_json(
            "up", "variant1", "--gpu", "a100:80Gi", "--max-usd-hr", "1.0", "--dry-run"
        )
        self.assertIn("- model: a100", sdl_doc["sdl"])
        self.assertIn("ram: 80Gi", sdl_doc["sdl"])

        plain_doc, _ = h.run_json(
            "up", "variant2", "--gpu", "a100", "--max-usd-hr", "1.0", "--dry-run"
        )
        self.assertIn("- model: a100", plain_doc["sdl"])
        self.assertNotIn("ram:", plain_doc["sdl"])

    def test_files_marks_a_listing_truncated_when_it_exceeds_the_limit(self) -> None:
        h = self.harness()
        h.run_json("up", "many1", "--gpu", "rtx4090", "--max-usd-hr", "1.0")
        deployment = h.active()[0]
        assert deployment.box is not None
        root = deployment.box.root
        for index in range(10_005):
            (root / f"f{index:05d}.txt").touch()
        doc, _ = h.run_json("files", "many1")
        self.assertTrue(doc["truncated"])
        self.assertEqual(10_000, len(doc["entries"]))
        self.assertGreaterEqual(doc["total"], 10_005)
        h.run_json("down", "many1")

    def test_receipt_includes_the_cost_of_a_failed_attempt_after_failover(self) -> None:
        h = self.harness()
        first = h.akash.providers[0]
        second = h.akash.providers[1]
        h.akash.faults.no_uri_providers.add(first.address)
        up_doc, _ = h.run_json(
            "up",
            "failover1",
            "--gpu",
            "rtx4090",
            "--max-usd-hr",
            "1.0",
            "--start-timeout",
            "0.02",
        )
        self.assertEqual(second.address, up_doc["provider"])
        h.run_json("down", "failover1")
        receipt_doc, _ = h.run_json("receipt", "failover1")
        self.assertEqual(2, len(receipt_doc["attempts"]))
        failed = receipt_doc["attempts"][0]
        self.assertEqual("closed", failed["phase"])
        self.assertGreater(failed["cost_usd"], 0)
        self.assertGreaterEqual(receipt_doc["cost_usd"], failed["cost_usd"])
        self.assertTrue(receipt_doc["closed_verified"])

    def test_runtime_budget_cap_halts_and_closes_the_box(self) -> None:
        h = self.harness()
        h.run_json("up", "cap1", "--gpu", "rtx4090", "--max-usd-hr", "0.036")
        h.set_budget("cap1", 0.000001)
        h.run_json("exec", "cap1", "long", "sleep 300")
        budget_doc, _ = h.run_json(
            "wait", "cap1", "long", "--every", "60", expect=EXIT_CODES[Kind.BUDGET_EXCEEDED]
        )
        self.assertEqual(Kind.BUDGET_EXCEEDED.value, budget_doc["outcome"])
        self.assertIn("--budget", budget_doc["message"])
        final_doc, _ = h.run_json("ls")
        self.assertEqual(0, final_doc["ours_open"])
        self.assertEqual([], h.active())

    def test_canary_is_account_scoped_and_flags_unexpected_spend(self) -> None:
        h = self.harness()
        clean_doc, _ = h.run_json("canary")
        self.assertEqual(0, clean_doc["active"])
        self.assertEqual(0, clean_doc["ours"])

        h.inject_active()
        spend_doc, _ = h.run_json("canary", expect=EXIT_CODES[Kind.UNEXPECTED_SPEND])
        self.assertEqual(1, spend_doc["active"])
        self.assertEqual(0, spend_doc["ours"])
        self.assertEqual(1, len(spend_doc["unexpected"]))
        self.assertEqual(Kind.UNEXPECTED_SPEND.value, spend_doc["outcome"])


class Master0111ParityAndCwdGetTest(CliContractBase):
    """Ported 0.1.11 CLI contract tests from master (c18d302) plus safe --get into cwd."""

    def test_0111_json_before_the_verb(self) -> None:
        from barge.surfaces.cli.main import parse

        verb, values, as_json, _ = parse(["--json", "ls"], {})
        self.assertEqual("ls", verb)
        self.assertTrue(as_json)
        self.assertEqual({}, values)

    def test_0111_json_after_the_verb(self) -> None:
        from barge.surfaces.cli.main import parse

        verb, values, as_json, _ = parse(["ls", "--json"], {})
        self.assertEqual("ls", verb)
        self.assertTrue(as_json)
        self.assertEqual({}, values)

    def test_0111_json_after_double_dash_is_the_jobs_argument(self) -> None:
        from barge.surfaces.cli.main import parse

        verb, values, as_json, _ = parse(
            ["run", "--max-usd-hr", "1.0", "--", "python", "x.py", "--json"], {}
        )
        self.assertEqual("run", verb)
        self.assertFalse(as_json)
        self.assertEqual("--json", values["command"][-1])

    def test_0111_files_verb_exists(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-m", "barge", "files", "--help"],
            env={**os.environ, "PYTHONPATH": str(SRC), "BARGE_NO_UPDATE_CHECK": "1"},
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(0, proc.returncode, proc.stderr)

    def test_0111_status_is_text_by_default_and_one_json_document(self) -> None:
        h = self.harness()
        h.run_json("up", "st1", "--gpu", "rtx4090", "--max-usd-hr", "1.0")
        h.run_json("down", "st1")
        text = h.run("status", "st1")
        self.assertEqual(0, text.returncode, text.stderr)
        self.assertIn("state     closed", text.stdout)
        self.assertFalse(text.stdout.lstrip().startswith("{"))
        data, _ = h.run_json("status", "st1")
        self.assertEqual("closed", data["state"])

    def test_0111_second_down_says_already_closed(self) -> None:
        h = self.harness()
        h.run_json("up", "d2", "--gpu", "rtx4090", "--max-usd-hr", "1.0")
        h.run_json("down", "d2")
        again = h.run("down", "d2")
        self.assertEqual(0, again.returncode, again.stderr)
        self.assertIn("already closed", again.stdout)

    def test_0111_jobs_json_is_one_document_with_no_open_boxes_and_errors_to_stderr(self) -> None:
        h = self.harness()
        empty, _ = h.run_json("jobs")
        self.assertEqual({}, empty["jobs"])
        self.assertEqual([], empty["unreachable_boxes"])

        h.run_json("up", "badj", "--gpu", "rtx4090", "--max-usd-hr", "1.0")
        deployment = h.active()[0]
        assert deployment.box is not None
        deployment.box.stop()
        proc = h.run("jobs")
        self.assertEqual(EXIT_CODES[Kind.PARTIAL_INVENTORY], proc.returncode)
        self.assertNotIn("badj", proc.stdout)
        self.assertIn("badj: unreachable", proc.stderr)
        h.run_json("down", "badj")

    def test_0111_uninstall_without_yes_is_not_success(self) -> None:
        h = self.harness()
        proc = h.run("uninstall")
        self.assertEqual(EXIT_CODES[Kind.INVALID_INPUT], proc.returncode)
        self.assertIn("--yes", proc.stdout + proc.stderr)

    def test_0111_login_without_a_terminal_is_a_clean_error(self) -> None:
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("AKASH_API_KEY", "BARGE_LIVE", "AKASH_CANARY_API_KEY")
        }
        env["PYTHONPATH"] = str(SRC)
        env["BARGE_NO_UPDATE_CHECK"] = "1"
        with tempfile.TemporaryDirectory(prefix="barge-login-notty-") as tmp:
            env["BARGE_STATE_DIR"] = tmp
            proc = subprocess.run(
                [sys.executable, "-m", "barge", "login"],
                cwd=REPO,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=30,
            )
        self.assertEqual(EXIT_CODES[Kind.INVALID_INPUT], proc.returncode)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertIn("terminal", proc.stderr.lower())

    def test_wait_get_and_get_into_cwd_preserve_siblings_and_block_escapes(self) -> None:
        from fakes import world

        from barge.kernel.ids import box_name, job_name
        from barge.kernel.outcome import DownloadFailed
        from barge.kernel.spec import BoxSpec
        from barge.workflows.attach import attach
        from barge.workflows.write import jobs, transfer, up

        spec = BoxSpec(gpu_models=("rtx4090",), gpus=1, hours=1.0, max_usd_hr=1.0)
        with world() as w, tempfile.TemporaryDirectory(prefix="barge-cwd-get-") as work_raw:
            work = Path(work_raw).resolve()
            outside = work.parent / f"outside-{work.name}"
            outside.mkdir()
            (work / "keep.txt").write_text("sibling-intact", encoding="utf-8")
            (work / "escape_link").symlink_to(outside)

            old_cwd = Path.cwd()
            try:
                os.chdir(work)
                up.start_box(w.env, box_name("cwdbox"), spec, w.env.budget(120))
                attached = attach(w.env, box_name("cwdbox"))

                # 1. wait --get out/:. downloads into cwd without deleting keep.txt
                cmd = (
                    f"{sys.executable} -c "
                    "\"import pathlib; p = pathlib.Path('out/nested'); "
                    "p.mkdir(parents=True, exist_ok=True); "
                    "(pathlib.Path('out') / 'result.json').write_text('{\\\"ok\\\": true}'); "
                    "(p / 'part.txt').write_text('nested-ok')\""
                )
                jobs.submit(w.env, attached, job_name("mkout"), cmd, False, w.env.budget(60))
                res = jobs.wait(
                    w.env,
                    box_name("cwdbox"),
                    job_name("mkout"),
                    every=0.05,
                    unreachable_min=0.5,
                    gets=["out/:."],
                    close=False,
                    budget=w.env.budget(60),
                )
                self.assertTrue(res.ok)
                self.assertEqual('{"ok": true}', (work / "result.json").read_text())
                self.assertEqual("nested-ok", (work / "nested" / "part.txt").read_text())
                self.assertEqual("sibling-intact", (work / "keep.txt").read_text())
                self.assertFalse(list(work.glob(".barge-get.*")))

                # 2. barge get into explicit <cwd> path and single file into '.'
                got_dir = transfer.get(
                    w.env, box_name("cwdbox"), "out/", str(work), w.env.budget(60)
                )
                self.assertTrue(got_dir.ok)
                self.assertEqual("sibling-intact", (work / "keep.txt").read_text())

                got_file = transfer.get(
                    w.env, box_name("cwdbox"), "out/result.json", ".", w.env.budget(60)
                )
                self.assertTrue(got_file.ok)
                self.assertEqual('{"ok": true}', (work / "result.json").read_text())

                # 3. Symlink escape inside cwd is still strictly blocked
                evil_src = work / "evil_src.txt"
                evil_src.write_text("pwned", encoding="utf-8")
                attached.client.put(evil_src, "evil/escape_link/pwn.txt", w.env.budget(30))
                with self.assertRaises(DownloadFailed):
                    transfer.get(w.env, box_name("cwdbox"), "evil/", ".", w.env.budget(60))
                self.assertFalse((outside / "pwn.txt").exists())
                self.assertEqual("sibling-intact", (work / "keep.txt").read_text())
            finally:
                os.chdir(old_cwd)
                shutil.rmtree(outside, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
