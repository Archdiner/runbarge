"""Red-team regressions for the CLI, MCP, rendering, and recipe surfaces."""

from __future__ import annotations

import contextlib
import importlib.util
import io as stdio
import json
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import patch

import pytest
from fakes import KEY, world

from barge.kernel.outcome import CorruptState, InvalidInput, JobFailed, Kind, Outcome, ok
from barge.surfaces.cli import main as cli_main
from barge.surfaces.handlers import HANDLERS, Context

REPO_ROOT = Path(__file__).resolve().parents[1]
RECIPES_DIR = REPO_ROOT / "recipes"

RECEIPT: dict[str, Any] = {
    "gpu": "rtx4090",
    "provider": "provider-1",
    "wall_s": 120,
    "cost_usd": 0.42,
    "attempts": [],
    "block_seconds": 6,
    "block_source": "live",
    "closed_verified": True,
    "funding": "trial",
    "outputs": ["out.txt"],
}

DURABLE_DATA: dict[str, Any] = {
    "box": "durable1",
    "run_id": "run-abc",
    "epochs": 2,
    "failovers": 1,
    "checkpoints_synced": 3,
    "total_cost_usd": 0.42,
    "outputs": ["out.txt"],
    "receipt": RECEIPT,
}


def _run_cli(failure: Exception | None = None) -> tuple[int, str, str]:
    out = stdio.StringIO()
    err = stdio.StringIO()
    make_env_patch = (
        patch.object(cli_main, "make_env", side_effect=failure)
        if failure is not None
        else patch.object(cli_main, "make_env", return_value=(None, "AKASH_API_KEY"))
    )
    with (
        make_env_patch,
        patch.object(cli_main, "update_notice", return_value=None),
        contextlib.redirect_stdout(out),
        contextlib.redirect_stderr(err),
    ):
        code = cli_main.main(["mcp"])
    return code, out.getvalue(), err.getvalue()


def _run_cli_with_env(env: Any, argv: list[str]) -> tuple[int, str, str]:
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


def _load_recipe(name: str) -> ModuleType:
    path = RECIPES_DIR / name
    spec = importlib.util.spec_from_file_location(f"recipe_{path.stem}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ProbeBox:
    def __init__(self, results: list[Any]) -> None:
        self.results = list(results)
        self.calls: list[tuple[str, float]] = []

    def sh(self, cmd: str, timeout: float = 50.0) -> dict[str, Any]:
        self.calls.append((cmd, timeout))
        item = self.results.pop(0)
        if isinstance(item, Exception):
            raise item
        return dict(item)


class TestServeRecipeHealthProbe:
    def test_retries_while_boot_is_failing_then_checks_code(self, monkeypatch: Any) -> None:
        serve = _load_recipe("serve.py")
        monkeypatch.setattr(serve, "HEALTH_PAUSE_S", 0.0)
        box = ProbeBox(
            [
                JobFailed("command exited 7"),
                {"code": 1, "out": "", "err": "connection refused"},
                {"code": 0, "out": "ok", "err": ""},
            ]
        )

        assert serve.wait_for_health(box, "curl -sf http://127.0.0.1:8081/health")
        assert len(box.calls) == 3
        assert all(timeout == 10.0 for _, timeout in box.calls)
        assert box.calls[0][0] == "curl -sf http://127.0.0.1:8081/health"

    def test_reads_code_not_exit_and_gives_up(self, monkeypatch: Any) -> None:
        serve = _load_recipe("serve.py")
        monkeypatch.setattr(serve, "HEALTH_PAUSE_S", 0.0)
        monkeypatch.setattr(serve, "HEALTH_ATTEMPTS", 2)
        box = ProbeBox(
            [
                {"exit": 0, "out": "", "err": ""},
                {"exit": 0, "out": "", "err": ""},
            ]
        )

        assert serve.wait_for_health(box, "curl -sf http://127.0.0.1:8081/health") is False
        assert len(box.calls) == 2


class TestDurableRunSurface:
    def test_handler_adds_job_phase_and_exit_to_durable_data(self) -> None:
        with world() as w:
            ctx = Context(
                w.env,
                "AKASH_API_KEY",
                {"AKASH_API_KEY": KEY, "BARGE_EXPERIMENTAL": "1"},
                lambda: KEY,
            )
            values: dict[str, Any] = {
                "name": "dr1",
                "gpu": "rtx4090",
                "max_usd_hr": 1.0,
                "durable": True,
                "command": ["true"],
            }
            with patch(
                "barge.surfaces.handlers.durable.run_durable",
                return_value=ok(dict(DURABLE_DATA)),
            ):
                outcome = HANDLERS["run"](ctx, values)

        assert outcome.kind is Kind.OK
        assert outcome.data["job_phase"] == "succeeded"
        assert outcome.data["job_exit"] == 0
        for key in (
            "box",
            "run_id",
            "epochs",
            "failovers",
            "checkpoints_synced",
            "total_cost_usd",
            "outputs",
            "receipt",
        ):
            assert key in outcome.data

    def test_human_render_never_prints_job_none_none(self) -> None:
        with (
            world() as w,
            patch(
                "barge.surfaces.handlers.durable.run_durable",
                return_value=ok(dict(DURABLE_DATA)),
            ),
        ):
            code, out, _ = _run_cli_with_env(
                w.env,
                [
                    "run",
                    "--experimental",
                    "--name",
                    "dr1",
                    "--gpu",
                    "rtx4090",
                    "--max-usd-hr",
                    "1.0",
                    "--durable",
                    "--",
                    "true",
                ],
            )

        assert code == 0
        assert "durable run durable1 succeeded exit 0 epochs=2 failovers=1 ckpts=3" in out
        assert "job None" not in out
        assert "receipt" in out

    def test_failed_durable_render_has_no_none_placeholders(self) -> None:
        failed = Outcome(Kind.JOB_FAILED, {"box": "durable1", "job_exit": 1}, "job failed")
        with (
            world() as w,
            patch(
                "barge.surfaces.handlers.durable.run_durable",
                return_value=failed,
            ),
        ):
            code, out, err = _run_cli_with_env(
                w.env,
                [
                    "run",
                    "--experimental",
                    "--name",
                    "dr1",
                    "--gpu",
                    "rtx4090",
                    "--max-usd-hr",
                    "1.0",
                    "--durable",
                    "--",
                    "true",
                ],
            )

        assert code == 1
        assert "durable run durable1 failed exit 1" in out
        assert "None" not in out
        assert "job failed" in err

    def test_json_render_keeps_durable_fields_and_job_keys(self) -> None:
        with (
            world() as w,
            patch(
                "barge.surfaces.handlers.durable.run_durable",
                return_value=ok(dict(DURABLE_DATA)),
            ),
        ):
            code, out, _ = _run_cli_with_env(
                w.env,
                [
                    "run",
                    "--experimental",
                    "--json",
                    "--name",
                    "dr1",
                    "--gpu",
                    "rtx4090",
                    "--max-usd-hr",
                    "1.0",
                    "--durable",
                    "--",
                    "true",
                ],
            )

        assert code == 0
        document = json.loads(out)
        assert document["job_phase"] == "succeeded"
        assert document["job_exit"] == 0
        assert document["epochs"] == 2
        assert document["checkpoints_synced"] == 3


class TestMcpExitCodes:
    @pytest.mark.parametrize(
        ("failure", "expected"),
        [
            (CorruptState("the store is corrupt", ("barge doctor --repair",)), 9),
            (InvalidInput("bad state dir"), 2),
        ],
    )
    def test_mcp_fails_closed_when_environment_is_broken(
        self, failure: Exception, expected: int
    ) -> None:
        code, out, err = _run_cli(failure)

        assert code == expected
        assert str(failure) in err
        assert out == ""

    def test_mcp_still_exits_zero_when_server_returns(self) -> None:
        with patch("barge.surfaces.mcp.server.serve", return_value=None) as serve:
            code, out, err = _run_cli()

        assert code == 0
        assert serve.call_count == 1
        assert out == ""
        assert err == ""
