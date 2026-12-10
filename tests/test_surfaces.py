from __future__ import annotations

import contextlib
import io as stdio
import json
import signal
import unittest
from typing import Any
from unittest.mock import patch

from fakes import KEY, world

import barge
from barge.kernel.outcome import EXIT_CODES, Kind, signal_exit
from barge.kernel.spec import BoxSpec
from barge.surfaces.cli import io as cli_io
from barge.surfaces.cli import main as cli_main
from barge.surfaces.handlers import HANDLERS, Context
from barge.surfaces.mcp import server as mcp_server
from barge.surfaces.registry import COMMAND_REGISTRY, mcp_tools


def _run_cli(env: Any, argv: list[str]) -> tuple[int, str, str]:
    out = stdio.StringIO()
    err = stdio.StringIO()
    with (
        patch.object(cli_main, "make_env", return_value=(env, "AKASH_API_KEY")),
        patch.object(cli_main, "update_notice", return_value=None),
        contextlib.redirect_stdout(out),
        contextlib.redirect_stderr(err),
    ):
        code = cli_main.main(argv)
    return code, out.getvalue(), err.getvalue()


class CliContractTest(unittest.TestCase):
    def test_every_registered_verb_has_a_handler_except_mcp(self) -> None:
        self.assertEqual(set(COMMAND_REGISTRY) - {"mcp"}, set(HANDLERS))

    def test_only_up_run_and_demo_rent_and_up_run_require_cap(self) -> None:
        renters = {verb for verb, cmd in COMMAND_REGISTRY.items() if cmd.rents}
        self.assertEqual({"up", "run", "demo"}, renters)
        for verb in ("up", "run"):
            args = {a.name: a for a in COMMAND_REGISTRY[verb].args}
            self.assertTrue(args["max_usd_hr"].required, verb)

    def test_json_output_is_single_valid_document_across_verbs(self) -> None:
        with world() as w:

            def check(argv: list[str], expected_exit: int = 0) -> dict[str, Any]:
                code, out, _ = _run_cli(w.env, [*argv, "--json"])
                self.assertEqual(expected_exit, code, (argv, out))
                doc = json.loads(out)
                self.assertIn("outcome", doc)
                self.assertIn("exit_code", doc)
                self.assertIn("message", doc)
                self.assertIn("next", doc)
                self.assertEqual(expected_exit, doc["exit_code"])
                return doc

            # Invalid input still produces one JSON document on stdout.
            bad = check(["up", "box1"], expected_exit=EXIT_CODES[Kind.INVALID_INPUT])
            self.assertEqual(Kind.INVALID_INPUT.value, bad["outcome"])

            # Dry run SDL
            dry = check(["up", "box1", "--gpus", "0", "--max-usd-hr", "0.05", "--dry-run"])
            self.assertIn("version:", dry["sdl"])

            # Quote
            q = check(["quote", "--gpu", "rtx4090", "--max-usd-hr", "1.0"])
            self.assertEqual(2, len(q["bids"]))

            # Full CLI lifecycle in --json mode across all verbs.
            up_doc = check(["up", "cli1", "--gpu", "rtx4090", "--max-usd-hr", "1.0"])
            self.assertEqual("cli1", up_doc["id"])

            src = w.root / "data.txt"
            src.write_text("cli-data")
            put_doc = check(["put", "cli1", str(src), "data.txt"])
            self.assertEqual("data.txt", put_doc["path"])

            files_doc = check(["files", "cli1"])
            self.assertIn("data.txt", [e["path"] for e in files_doc["entries"]])

            sh_doc = check(["sh", "cli1", "cat data.txt"])
            self.assertEqual("cli-data", sh_doc["out"])

            exec_doc = check(["exec", "cli1", "j1", "sleep 30"])
            self.assertEqual("j1", exec_doc["job"])

            jobs_doc = check(["jobs"])
            self.assertIn("cli1", jobs_doc["jobs"])

            job_doc = check(["job", "cli1", "j1"])
            self.assertIn("state", job_doc)

            logs_doc = check(["logs", "cli1", "j1"])
            self.assertIn("log", logs_doc)

            kill_doc = check(["kill", "cli1", "j1"])
            self.assertIn("state", kill_doc)

            st_doc = check(["status", "cli1"])
            self.assertEqual("ready", st_doc["state"])

            cost_one = check(["cost", "cli1"])
            self.assertEqual("cli1", cost_one["name"])

            cost_all = check(["cost"])
            self.assertIn("today_usd", cost_all)

            rec_doc = check(["receipt", "cli1"])
            self.assertIn("cost_usd", rec_doc)

            ls_doc = check(["ls"])
            self.assertEqual(1, ls_doc["ours_open"])

            dst = w.root / "got.txt"
            get_doc = check(["get", "cli1", "data.txt", str(dst)])
            self.assertEqual(1, get_doc["files"])
            self.assertEqual("cli-data", dst.read_text())

            down_doc = check(["down", "cli1"])
            self.assertTrue(down_doc["closed"])

            gc_doc = check(["gc"])
            self.assertFalse(gc_doc["applied"])

            led_doc = check(["ledger"])
            self.assertEqual(2, len(led_doc["rows"]))

            can_doc = check(["canary"])
            self.assertEqual(0, can_doc["active"])

            doc_doc = check(["doctor"])
            self.assertTrue(doc_doc["key_valid"])

            upd_doc = check(["update", "--check"])
            self.assertIn("current", upd_doc)

            sk_root = w.root / "sk"
            sk_root.mkdir()
            sk_doc = check(["skill", "install", "--path", str(sk_root)])
            self.assertIn("skill", sk_doc)

            un_fail = check(["uninstall"], expected_exit=EXIT_CODES[Kind.INVALID_INPUT])
            self.assertEqual(Kind.INVALID_INPUT.value, un_fail["outcome"])

    def test_signal_interruption_exits_with_128_plus_signum(self) -> None:
        with world() as w:
            with patch.object(cli_main, "execute", side_effect=cli_io.Interrupted(signal.SIGTERM)):
                code, out, err = _run_cli(w.env, ["ls"])
            self.assertEqual(signal_exit(signal.SIGTERM), code)
            self.assertEqual("", out)
            self.assertIn(f"signal {int(signal.SIGTERM)}", err)

    def test_notice_goes_to_stderr_not_stdout_in_json_mode(self) -> None:
        with world() as w:
            out = stdio.StringIO()
            err = stdio.StringIO()
            with (
                patch.object(cli_main, "make_env", return_value=(w.env, "AKASH_API_KEY")),
                patch.object(
                    cli_main, "update_notice", return_value="barge 0.2.0: 0.3.0 available"
                ),
                contextlib.redirect_stdout(out),
                contextlib.redirect_stderr(err),
            ):
                code = cli_main.main(["ls", "--json"])
            self.assertEqual(0, code)
            doc = json.loads(out.getvalue())
            self.assertEqual(0, doc["ours_open"])
            self.assertIn("0.3.0 available", err.getvalue())


class SdkContractTest(unittest.TestCase):
    def test_sdk_box_context_manager_and_one_shot_run(self) -> None:
        spec = BoxSpec(gpu_models=("rtx4090",), gpus=1, hours=1, max_usd_hr=1.0)
        with world() as w:
            src = w.root / "in.txt"
            src.write_text("sdk-hello")
            dst = w.root / "out.txt"
            with barge.Box("sdk1", spec, env=w.env) as box:
                box.put(str(src), "in.txt")
                self.assertEqual("sdk-hello", box.sh("cat in.txt")["out"])
                job = box.run("j", "cp in.txt out.txt && echo ok")
                waited = job.wait(gets=[f"out.txt:{dst}"], every=0.2)
                self.assertTrue(waited.ok)
                self.assertIn("ok", job.logs())
                self.assertIn("out.txt", [e["path"] for e in box.files()["entries"]])
                self.assertEqual("ready", box.status()["state"])
                self.assertEqual("sdk1", box.cost()["name"])
            self.assertEqual("sdk-hello", dst.read_text())
            self.assertEqual([], w.akash.active())

            dst2 = w.root / "run_out.txt"
            res = barge.run(
                spec,
                "echo from-run > r.txt",
                gets=[f"r.txt:{dst2}"],
                name="sdkrun",
                every=0.2,
                env=w.env,
            )
            self.assertTrue(res.ok)
            self.assertEqual("from-run\n", dst2.read_text())
            self.assertEqual([], w.akash.active())


class McpContractTest(unittest.TestCase):
    def test_mcp_protocol_and_tools_wrap_same_registry(self) -> None:
        with world() as w:
            ctx = Context(w.env, "AKASH_API_KEY", {"AKASH_API_KEY": KEY}, lambda: KEY)

            init = mcp_server.handle(ctx, {"jsonrpc": "2.0", "id": 1, "method": "initialize"})
            assert init is not None
            self.assertEqual(barge.__version__, init["result"]["serverInfo"]["version"])

            self.assertIsNone(
                mcp_server.handle(ctx, {"jsonrpc": "2.0", "method": "notifications/initialized"})
            )

            ping = mcp_server.handle(ctx, {"jsonrpc": "2.0", "id": 2, "method": "ping"})
            assert ping is not None
            self.assertEqual({}, ping["result"])

            listed = mcp_server.handle(ctx, {"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
            assert listed is not None
            names = {t["name"] for t in listed["result"]["tools"]}
            self.assertEqual({t["name"] for t in mcp_tools()}, names)
            self.assertIn("up", names)
            self.assertIn("list_active", names)
            self.assertIn("canary", names)

            # Call up -> list_active -> down via MCP.
            up_reply = mcp_server.handle(
                ctx,
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "up",
                        "arguments": {"name": "mcp1", "gpu": "rtx4090", "max_usd_hr": 1.0},
                    },
                },
            )
            assert up_reply is not None
            self.assertFalse(up_reply["result"]["isError"])
            up_payload = json.loads(up_reply["result"]["content"][0]["text"])
            self.assertEqual("mcp1", up_payload["id"])

            ls_reply = mcp_server.handle(
                ctx,
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {"name": "list_active", "arguments": {}},
                },
            )
            assert ls_reply is not None
            ls_payload = json.loads(ls_reply["result"]["content"][0]["text"])
            self.assertEqual(1, ls_payload["ours_open"])

            down_reply = mcp_server.handle(
                ctx,
                {
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "tools/call",
                    "params": {"name": "down", "arguments": {"name": "mcp1"}},
                },
            )
            assert down_reply is not None
            self.assertFalse(down_reply["result"]["isError"])
            self.assertEqual([], w.akash.active())

            # Unknown tool returns structured error JSON.
            unk = mcp_server.handle(
                ctx,
                {
                    "jsonrpc": "2.0",
                    "id": 7,
                    "method": "tools/call",
                    "params": {"name": "nope", "arguments": {}},
                },
            )
            assert unk is not None
            self.assertTrue(unk["result"]["isError"])
            unk_doc = json.loads(unk["result"]["content"][0]["text"])
            self.assertEqual(Kind.INVALID_INPUT.value, unk_doc["outcome"])

            # Unknown JSON-RPC method returns -32601.
            bad_m = mcp_server.handle(ctx, {"jsonrpc": "2.0", "id": 8, "method": "bogus"})
            assert bad_m is not None
            self.assertEqual(-32601, bad_m["error"]["code"])


class HeadlessKeyringAndFollowLogsTest(unittest.TestCase):
    def test_headless_keyring_failure_raises_clean_invalid_input_without_key_leak(self) -> None:
        from unittest.mock import patch

        from fakes import KEY

        from barge.kernel.outcome import InvalidInput
        from barge.store import config as store_config
        from barge.workflows.write import account

        def broken_keyring(service: str, user: str, key: str) -> None:
            raise RuntimeError("No recommended backend was available")

        with world() as w, patch("keyring.set_password", side_effect=broken_keyring):
            with self.assertRaises(InvalidInput) as ctx:
                account.login(w.env, KEY, from_env=False, budget=w.env.budget(60))
            msg = str(ctx.exception)
            self.assertIn("AKASH_API_KEY", msg)
            self.assertNotIn(KEY, msg)

        with patch("keyring.set_password", side_effect=broken_keyring):
            with self.assertRaises(InvalidInput) as ctx2:
                store_config.store_keyring_key("never-leak-this-secret")
            self.assertNotIn("never-leak-this-secret", str(ctx2.exception))

    def test_logs_follow_streams_chunks_and_rejects_json_combo(self) -> None:
        import sys

        from barge.kernel.ids import box_name, job_name
        from barge.kernel.outcome import InvalidInput
        from barge.kernel.spec import BoxSpec
        from barge.surfaces.cli.main import parse
        from barge.surfaces.handlers import HANDLERS, Context
        from barge.workflows.write import down, jobs, up

        verb, vals, as_json, _ = parse(["logs", "b1", "j1", "-f", "--every", "0.2"], {})
        self.assertEqual("logs", verb)
        self.assertTrue(vals["follow"])
        self.assertEqual(0.2, vals["every"])
        self.assertFalse(as_json)

        with world() as w:
            spec = BoxSpec(gpu_models=("rtx4090",), max_usd_hr=1.0, hours=1.0)
            up.start_box(w.env, box_name("logbox"), spec, w.env.budget(600))
            py = sys.executable
            cmd = (
                f'{py} -u -c \'import time; print("line-one"); '
                'time.sleep(0.15); print("line-two")\''
            )
            jobs.exec_job(
                w.env, box_name("logbox"), job_name("stream"), cmd, False, w.env.budget(60)
            )
            streamed: list[str] = []
            ctx = Context(
                w.env,
                "env",
                {},
                lambda: "",
                write_out=streamed.append,
                as_json=False,
            )
            res = HANDLERS["logs"](
                ctx, {"name": "logbox", "job": "stream", "tail": 4000, "follow": True, "every": 0.1}
            )
            self.assertEqual(Kind.OK, res.kind)
            self.assertTrue(res.data["followed"])
            self.assertEqual(0, res.data["exit"])
            joined = "".join(streamed)
            self.assertIn("line-one", joined)
            self.assertIn("line-two", joined)

            json_ctx = Context(
                w.env, "env", {}, lambda: "", write_out=streamed.append, as_json=True
            )
            with self.assertRaises(InvalidInput):
                HANDLERS["logs"](
                    json_ctx,
                    {"name": "logbox", "job": "stream", "tail": 4000, "follow": True, "every": 0.1},
                )
            down.down(w.env, box_name("logbox"), w.env.budget(60))


if __name__ == "__main__":
    unittest.main()
