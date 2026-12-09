from __future__ import annotations

import contextlib
import io as stdio
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fakes import KEY, world

from barge.akash.clock import SystemClock
from barge.akash.transport import Response
from barge.kernel.budget import ExecutionBudget
from barge.kernel.checkpoint import CheckpointManifest, PresignedGrant
from barge.kernel.ids import box_name, job_name
from barge.kernel.outcome import InvalidInput
from barge.kernel.spec import BoxSpec
from barge.remote.client import BoxClient
from barge.remote.sync import (
    pull_checkpoint_local,
    pull_checkpoint_presigned,
    push_checkpoint_presigned,
    restore_checkpoint_local,
)
from barge.surfaces.cli import main as cli_main
from barge.surfaces.handlers import HANDLERS, Context
from barge.workflows.write import durable, watcher

REPO = Path(__file__).resolve().parents[1]


class _ForbiddenTransport:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def send(
        self,
        method: str,
        url: str,
        *,
        timeout: float,
        headers: dict[str, str] | None = None,
        json: Any = None,
        data: bytes | None = None,
    ) -> Response:
        self.calls.append((method, url))
        raise AssertionError(f"unexpected outbound HTTP call: {method} {url}")


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("AKASH_API_KEY", "BARGE_LIVE", "AKASH_CANARY_API_KEY", "BARGE_EXPERIMENTAL")
    }
    env["BARGE_NO_UPDATE_CHECK"] = "1"
    env["PYTHONPATH"] = str(REPO / "src")
    if extra:
        env.update(extra)
    return env


def test_default_help_hides_experimental_commands_and_flags() -> None:
    top = subprocess.run(
        [sys.executable, "-m", "barge", "--help"],
        env=_clean_env(),
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    for hidden in ("watch", "--experimental", "--durable", "--ckpt-dir", "--webhook"):
        assert hidden not in top.stdout, f"default --help exposed {hidden!r}"

    run_help = subprocess.run(
        [sys.executable, "-m", "barge", "run", "--help"],
        env=_clean_env(),
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    for hidden in ("--durable", "--ckpt-dir", "--max-epochs", "--webhook"):
        assert hidden not in run_help.stdout, f"default run --help exposed {hidden!r}"

    exp_top = subprocess.run(
        [sys.executable, "-m", "barge", "--help"],
        env=_clean_env({"BARGE_EXPERIMENTAL": "1"}),
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert "watch" in exp_top.stdout

    exp_run = subprocess.run(
        [sys.executable, "-m", "barge", "run", "--help"],
        env=_clean_env({"BARGE_EXPERIMENTAL": "1"}),
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    for flag in ("--durable", "--ckpt-dir", "--max-epochs", "--webhook"):
        assert flag in exp_run.stdout


def test_docs_hide_experimental_surface_and_document_breaking_exit_codes() -> None:
    agents = (REPO / "AGENTS.md").read_text(encoding="utf-8")
    assert len(agents.splitlines()) < 60
    for pointer in ("FEATURE_MAP.json", "docs/statechart.mmd", "scripts/verify.sh"):
        assert pointer in agents
    assert "\u2014" not in agents

    forbidden = (
        "barge watch",
        "--durable",
        "--ckpt-dir",
        "$BARGE_CKPT",
        "barge.checkpoint(",
        "--webhook",
    )
    for rel in ("SKILL.md", "llms.txt", "site/llms.txt"):
        text = (REPO / rel).read_text(encoding="utf-8")
        assert "\u2014" not in text, f"em dash in {rel}"
        for token in forbidden:
            assert token not in text, f"{rel} leaked experimental token {token!r}"

    for rel in ("SKILL.md", "llms.txt", "CHANGELOG.md"):
        text = (REPO / rel).read_text(encoding="utf-8")
        assert "\u2014" not in text, f"em dash in {rel}"
        assert "job_failed" in text
        assert "unexpected_spend" in text
        assert "15" in text


def test_webhooks_are_completely_inert_when_experimental_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("BARGE_EXPERIMENTAL", raising=False)
    transport = _ForbiddenTransport()
    notifier = watcher.WebhookNotifier(transport, "https://example.invalid/hook", "super-secret")
    assert notifier.experimental is False
    assert notifier.url == ""
    assert notifier.secret == ""
    assert notifier.notify("started", {"box": "b1"}) is False
    assert notifier.notify("completed", {"box": "b1"}) is False
    assert transport.calls == []


def test_watch_and_durable_fail_closed_when_experimental_unset(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("BARGE_EXPERIMENTAL", raising=False)
    spec = BoxSpec(gpu_models=("rtx4090",), gpus=1, hours=1.0, max_usd_hr=1.0)
    with world() as w:
        with pytest.raises(InvalidInput, match="BARGE_EXPERIMENTAL=1"):
            watcher.watch_detached(
                w.env,
                box_name("b1"),
                job_name("train"),
                w.env.budget(60),
                webhook_url="https://example.invalid/hook",
                webhook_secret="secret-never-used",
            )
        with pytest.raises(InvalidInput, match="BARGE_EXPERIMENTAL=1"):
            durable.run_durable(
                w.env,
                box_name("dur1"),
                spec,
                "true",
                ckpt_local_dir=tmp_path / "ckpts",
                budget=w.env.budget(60),
            )
        assert list(w.akash.deployments) == []
        assert not (w.env.root / "watcher-b1.json").exists()


def test_checkpoint_sync_functions_fail_closed_when_experimental_unset(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("BARGE_EXPERIMENTAL", raising=False)
    transport = _ForbiddenTransport()
    clock = SystemClock()
    budget = ExecutionBudget(clock.now() + 30.0, clock)
    client = BoxClient("http://127.0.0.1:1", "tok", transport)
    manifest = CheckpointManifest(run_id="inst:r1", epoch=0, step=1, created_at=100.0, files=())
    grant = PresignedGrant(
        rel_path="manifest.json",
        put_url="https://example.invalid/manifest.json",
        expires_at=200.0,
        epoch=0,
        step=1,
    )
    with pytest.raises(InvalidInput, match="BARGE_EXPERIMENTAL=1"):
        pull_checkpoint_local(client, "ckpt", tmp_path / "store", 0, budget)
    with pytest.raises(InvalidInput, match="BARGE_EXPERIMENTAL=1"):
        restore_checkpoint_local(client, tmp_path / "store", "ckpt", budget)
    with pytest.raises(InvalidInput, match="BARGE_EXPERIMENTAL=1"):
        push_checkpoint_presigned(transport, tmp_path, manifest, {}, grant, 100.0, budget)
    with pytest.raises(InvalidInput, match="BARGE_EXPERIMENTAL=1"):
        pull_checkpoint_presigned(
            transport, "https://example.invalid/manifest.json", {}, tmp_path / "dl", 0, budget
        )
    assert transport.calls == []


def test_cli_and_handlers_reject_experimental_flags_without_opt_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("BARGE_EXPERIMENTAL", raising=False)
    with world() as w:
        ctx = Context(w.env, "AKASH_API_KEY", {"AKASH_API_KEY": KEY}, lambda: KEY)
        with pytest.raises(InvalidInput, match="BARGE_EXPERIMENTAL=1"):
            HANDLERS["watch"](ctx, {"name": "b1", "job": "j1"})
        with pytest.raises(InvalidInput, match="BARGE_EXPERIMENTAL=1"):
            HANDLERS["run"](
                ctx,
                {
                    "name": "b1",
                    "gpu": "rtx4090",
                    "max_usd_hr": 1.0,
                    "durable": True,
                    "command": ["true"],
                },
            )
        with pytest.raises(InvalidInput, match="BARGE_EXPERIMENTAL=1"):
            HANDLERS["run"](
                ctx,
                {
                    "name": "b1",
                    "gpu": "rtx4090",
                    "max_usd_hr": 1.0,
                    "webhook": "https://example.invalid/hook",
                    "command": ["true"],
                },
            )
        assert list(w.akash.deployments) == []

        for argv in (
            ["--json", "watch", "b1", "j1"],
            ["--json", "run", "--durable", "--max-usd-hr", "1.0", "--", "true"],
            [
                "--json",
                "run",
                "--webhook",
                "https://example.invalid/hook",
                "--max-usd-hr",
                "1.0",
                "--",
                "true",
            ],
        ):
            out, err = stdio.StringIO(), stdio.StringIO()
            with (
                patch.object(cli_main, "make_env", return_value=(w.env, "AKASH_API_KEY")),
                patch.object(cli_main, "update_notice", return_value=None),
                contextlib.redirect_stdout(out),
                contextlib.redirect_stderr(err),
            ):
                code = cli_main.main(argv)
            assert code == 2, (
                f"expected exit 2 for {argv}, got {code}: {out.getvalue()} {err.getvalue()}"
            )
            doc = json.loads(out.getvalue())
            assert doc["outcome"] == "invalid_input"
            assert "BARGE_EXPERIMENTAL=1" in doc["message"]
        assert list(w.akash.deployments) == []
