"""Red-team round 2 regressions for the CLI, jobs, reads, login, kill, and recipe."""

from __future__ import annotations

import contextlib
import importlib.util
import io as stdio
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import patch

import pytest
from fakes import world

from barge.kernel.ids import box_name, job_name
from barge.kernel.outcome import (
    AkashRejected,
    CorruptState,
    InvalidInput,
    JobLost,
    Kind,
    NotFound,
    ok,
)
from barge.kernel.settings import Settings
from barge.kernel.spec import BoxSpec
from barge.surfaces.cli import io as cli_io
from barge.surfaces.cli import main as cli_main
from barge.surfaces.cli import render
from barge.workflows.read import boxes as read_boxes
from barge.workflows.write import down, jobs, up

REPO_ROOT = Path(__file__).resolve().parents[1]
RECIPES_DIR = REPO_ROOT / "recipes"

GPU = BoxSpec(
    gpu_models=("rtx4090",), gpus=1, cpu=4, mem="16Gi", disk="20Gi", hours=1, max_usd_hr=1.0
)

CORRUPT = CorruptState("the store is corrupt", ("barge doctor --repair",))


def _load_recipe(name: str) -> ModuleType:
    path = RECIPES_DIR / name
    spec = importlib.util.spec_from_file_location(f"recipe_{path.stem}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_uninstall(argv: list[str], tmp_path: Path) -> tuple[int, str, str, Any]:
    out = stdio.StringIO()
    err = stdio.StringIO()
    with (
        patch.object(cli_main, "make_env", side_effect=CORRUPT),
        patch.object(cli_main, "update_notice", return_value=None),
        patch("barge.store.config.load_settings", return_value=Settings(state_dir=tmp_path)),
        patch("barge.workflows.write.account.uninstall", return_value=ok({})) as uninstall,
        contextlib.redirect_stdout(out),
        contextlib.redirect_stderr(err),
    ):
        code = cli_main.main(argv)
    return code, out.getvalue(), err.getvalue(), uninstall


class TestUninstallPurgeGuard:
    def test_purge_without_yes_never_reaches_uninstall(self, tmp_path: Path) -> None:
        code, out, err, uninstall = _run_uninstall(["uninstall", "--purge"], tmp_path)

        assert code == 2
        assert uninstall.call_count == 0
        assert out == ""
        assert "pass --yes" in err

    def test_purge_with_yes_still_uninstalls(self, tmp_path: Path) -> None:
        code, _, err, uninstall = _run_uninstall(["uninstall", "--purge", "--yes"], tmp_path)

        assert code == 0
        assert err == ""
        uninstall.assert_called_once_with(tmp_path, True)


class TestJobNameConflict:
    def test_second_command_for_the_same_job_is_invalid_input(self) -> None:
        with world() as w:
            up.start_box(w.env, box_name("d5box"), GPU, w.env.budget(600))
            try:
                first = jobs.exec_job(
                    w.env,
                    box_name("d5box"),
                    job_name("train"),
                    "echo one",
                    False,
                    w.env.budget(60),
                )
                assert first.kind is Kind.OK
                with pytest.raises(InvalidInput) as ctx:
                    jobs.exec_job(
                        w.env,
                        box_name("d5box"),
                        job_name("train"),
                        "echo two",
                        False,
                        w.env.budget(60),
                    )
                outcome = ctx.value.outcome()
                assert outcome.kind is Kind.INVALID_INPUT
                assert outcome.exit_code == 2
                assert "already exists" in outcome.message
            finally:
                down.down(w.env, box_name("d5box"), w.env.budget(600))


class TestJobNotFound:
    def test_unknown_job_name_is_not_found_not_job_lost(self) -> None:
        with world() as w:
            up.start_box(w.env, box_name("d8box"), GPU, w.env.budget(600))
            try:
                with pytest.raises(NotFound) as ctx:
                    jobs.wait(
                        w.env,
                        box_name("d8box"),
                        job_name("typo"),
                        [],
                        False,
                        0.2,
                        5.0,
                        w.env.budget(60),
                    )
                outcome = ctx.value.outcome()
                assert outcome.kind is Kind.NOT_FOUND
                assert outcome.exit_code == 14
                assert outcome.message == "no job typo on d8box"
                assert outcome.next_steps == ("barge jobs d8box",)
            finally:
                down.down(w.env, box_name("d8box"), w.env.budget(600))

    def test_job_recorded_locally_still_disappears_as_job_lost(self) -> None:
        with world() as w:
            rec = up.start_box(w.env, box_name("d8lost"), GPU, w.env.budget(600))
            assert rec.ready is not None and rec.ready.dseq is not None
            try:
                jobs.exec_job(
                    w.env,
                    box_name("d8lost"),
                    job_name("long"),
                    "sleep 60",
                    False,
                    w.env.budget(60),
                )
                w.akash.restart_container(rec.ready.dseq)
                with pytest.raises(JobLost):
                    jobs.wait(
                        w.env,
                        box_name("d8lost"),
                        job_name("long"),
                        [],
                        False,
                        0.2,
                        5.0,
                        w.env.budget(60),
                    )
            finally:
                down.down(w.env, box_name("d8lost"), w.env.budget(600))


class TestConsoleOutageReads:
    def test_status_degrades_to_partial_inventory(self) -> None:
        with world() as w:
            up.start_box(w.env, box_name("d9box"), GPU, w.env.budget(600))
            try:
                w.akash.faults.console_down = True
                outcome = read_boxes.status(w.env, box_name("d9box"), w.env.budget(120))
                assert outcome.kind is Kind.PARTIAL_INVENTORY
                assert outcome.exit_code == 8
                assert outcome.data["chain_now"] == "unreachable"
                assert "could not check Akash" in outcome.message
                assert outcome.next_steps == ("barge doctor",)
            finally:
                w.akash.faults.console_down = False
                down.down(w.env, box_name("d9box"), w.env.budget(600))

    def test_canary_console_outage_is_akash_rejected(self) -> None:
        with world() as w:
            w.akash.faults.console_down = True
            with pytest.raises(AkashRejected) as ctx:
                read_boxes.canary(w.env, w.env.budget(30))
            outcome = ctx.value.outcome()
            assert outcome.kind is Kind.AKASH_REJECTED
            assert outcome.exit_code == 13
            assert "could not reach Akash Console for canary" in outcome.message
            assert outcome.next_steps == ("barge doctor",)


class TestKillAlreadyEnded:
    def test_kill_carries_a_message_for_an_ended_job(self) -> None:
        with world() as w:
            up.start_box(w.env, box_name("d12box"), GPU, w.env.budget(600))
            try:
                jobs.exec_job(
                    w.env,
                    box_name("d12box"),
                    job_name("done"),
                    "true",
                    False,
                    w.env.budget(60),
                )
                jobs.wait(
                    w.env,
                    box_name("d12box"),
                    job_name("done"),
                    [],
                    False,
                    0.2,
                    5.0,
                    w.env.budget(60),
                )
                outcome = jobs.kill(w.env, box_name("d12box"), job_name("done"), w.env.budget(60))
                assert outcome.kind is Kind.OK
                assert outcome.data["already"] is True
                assert outcome.message == (f"job done on d12box is already {outcome.data['state']}")
                stdout, stderr = render.human("kill", outcome)
                assert stdout == [outcome.message]
                assert stderr == []
            finally:
                down.down(w.env, box_name("d12box"), w.env.budget(600))

    def test_already_without_a_message_never_renders_an_empty_line(self) -> None:
        outcome = ok({"box": "b", "job": "j", "state": "exited", "already": True})

        stdout, _ = render.human("kill", outcome)

        assert stdout
        assert all(line for line in stdout)


class TestServeRecipeHealth:
    def test_serve_stops_before_the_client_when_health_never_answers(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        serve = _load_recipe("serve.py")
        boxes: list[Any] = []

        class RecipeServer:
            def kill(self) -> None:
                pass

        class RecipeBox:
            def __init__(self, name: str, spec: Any, say: Any = None) -> None:
                self.name = name
                self.runs: list[str] = []
                self.closed = False

            def open(self) -> RecipeBox:
                return self

            def put(self, local: str, remote: str) -> None:
                pass

            def run(self, name: str, cmd: str, resume: bool = False) -> RecipeServer:
                self.runs.append(name)
                return RecipeServer()

            def close(self) -> None:
                self.closed = True

        def factory(name: str, spec: Any, say: Any = None) -> RecipeBox:
            box = RecipeBox(name, spec, say)
            boxes.append(box)
            return box

        monkeypatch.setattr(serve, "Box", factory)
        monkeypatch.setattr(serve, "wait_for_health", lambda box, cmd: False)
        monkeypatch.setattr(sys, "argv", ["serve.py"])

        with pytest.raises(RuntimeError, match="did not become healthy"):
            serve.main()

        assert len(boxes) == 1
        assert boxes[0].runs == ["serve"]
        assert boxes[0].closed is True


class TestLoginWithoutTty:
    @pytest.mark.parametrize("error", [EOFError(), OSError("no tty")])
    def test_prompt_secret_maps_missing_terminal_to_invalid_input(self, error: Exception) -> None:
        with (
            patch("getpass.getpass", side_effect=error),
            pytest.raises(InvalidInput) as ctx,
        ):
            cli_io.prompt_secret("Akash API key (hidden): ")

        outcome = ctx.value.outcome()
        assert outcome.kind is Kind.INVALID_INPUT
        assert outcome.exit_code == 2
        assert "no interactive terminal available" in outcome.message

    def test_login_with_closed_stdin_exits_two(self, tmp_path: Path) -> None:
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in {"AKASH_API_KEY", "BARGE_LIVE"}
        }
        env["PYTHONPATH"] = str(REPO_ROOT / "src")
        env["HOME"] = str(tmp_path)
        env["BARGE_NO_UPDATE_CHECK"] = "1"
        code = "from barge.surfaces.cli.main import main; raise SystemExit(main(['login']))"
        proc = subprocess.run(
            [sys.executable, "-c", code],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=env,
            start_new_session=True,
            timeout=120,
        )

        assert proc.returncode == 2
        assert "no interactive terminal available" in proc.stderr
        assert "AKASH_API_KEY" in proc.stderr
