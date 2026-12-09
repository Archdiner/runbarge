"""Red-team round 3 regressions for staging, checkpoints, config recovery, and recipes."""

from __future__ import annotations

import argparse
import ast
import contextlib
import hashlib
import importlib.util
import io as stdio
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import patch

import pytest

from barge.kernel.checkpoint import CheckpointFile, validate_rel_path
from barge.kernel.outcome import InvalidInput, ok
from barge.remote import staging
from barge.store import config as store_config
from barge.surfaces.cli import main as cli_main

REPO_ROOT = Path(__file__).resolve().parents[1]
RECIPES_DIR = REPO_ROOT / "recipes"


def _load_recipe(name: str) -> ModuleType:
    path = RECIPES_DIR / name
    spec = importlib.util.spec_from_file_location(f"recipe_{path.stem}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _shell_parses(command: str) -> None:
    proc = subprocess.run(["sh", "-n"], input=command, text=True, capture_output=True)
    assert proc.returncode == 0, proc.stderr


def _run_main(argv: list[str]) -> tuple[int, str, str]:
    out = stdio.StringIO()
    err = stdio.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli_main.main(argv)
    return code, out.getvalue(), err.getvalue()


def _raise_invalid(_say: Any, *, env_vars: Any) -> Any:
    raise InvalidInput("cannot read config file config.toml: permission denied")


def _raise_invalid_settings(*_args: Any, **_kwargs: Any) -> Any:
    raise InvalidInput("cannot read config file config.toml: permission denied")


# C3-1: staged_dir must refuse home, cwd, and any ancestor of cwd.


def test_staged_dir_rejects_home() -> None:
    with pytest.raises(InvalidInput) as ctx, staging.staged_dir(Path.home(), "tok"):
        pass

    assert "home directory" in str(ctx.value)
    assert ctx.value.outcome().exit_code == 2


def test_staged_dir_rejects_cwd_and_ancestors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = tmp_path / "parent"
    child = parent / "child"
    child.mkdir(parents=True)
    monkeypatch.chdir(child)

    for target in (child, parent):
        stage = target.with_name(f".{target.name}.barge-get.tok")
        with pytest.raises(InvalidInput) as ctx, staging.staged_dir(target, "tok"):
            pass
        assert "current directory/ancestor" in str(ctx.value)
        assert not stage.exists()


def test_staged_dir_still_accepts_a_dedicated_folder(tmp_path: Path) -> None:
    target = tmp_path / "out"
    with staging.staged_dir(target, "tok") as stage:
        (stage / "file.bin").write_bytes(b"data")

    assert (target / "file.bin").read_bytes() == b"data"


# C3-2: reserved checkpoint names are case-insensitive.


@pytest.mark.parametrize("raw", ["MANIFEST.json", "Latest.JSON", "MaNiFeSt.JsOn"])
def test_reserved_checkpoint_names_are_case_insensitive(raw: str) -> None:
    with pytest.raises(InvalidInput) as ctx:
        validate_rel_path(raw)
    assert "reserved name" in str(ctx.value)
    with pytest.raises(InvalidInput):
        CheckpointFile(raw, 1, "0" * 64)


def test_nested_checkpoint_names_are_still_allowed_case_insensitively() -> None:
    assert validate_rel_path("nested/MANIFEST.json") == "nested/MANIFEST.json"


# C3-3: downloading onto an existing directory is clean invalid input.


def test_download_onto_existing_directory_is_invalid_input(tmp_path: Path) -> None:
    target_dir = tmp_path / "existing"
    target_dir.mkdir()
    target = staging.local_target(str(target_dir))
    digest = hashlib.sha256(b"").hexdigest()

    with pytest.raises(InvalidInput) as ctx:
        staging.download(lambda offset, size: b"", 0, digest, target, 8)

    assert "is a directory" in str(ctx.value)
    assert ctx.value.outcome().exit_code == 2
    assert sorted(path.name for path in tmp_path.iterdir()) == ["existing"]


# D-13: an unreadable config.toml is a clean invalid input, never a traceback.


def test_load_settings_unreadable_config_is_invalid_input(tmp_path: Path) -> None:
    config_dir = tmp_path / "config.toml"
    config_dir.mkdir()

    with pytest.raises(InvalidInput) as ctx:
        store_config.load_settings(path=config_dir, env={})

    assert "cannot read config file" in str(ctx.value)
    assert ctx.value.outcome().exit_code == 2


def test_doctor_json_with_unreadable_config_exits_two(tmp_path: Path) -> None:
    home = tmp_path / "home"
    config = home / ".config" / "barge" / "config.toml"
    config.mkdir(parents=True)
    env = {
        key: value
        for key, value in os.environ.items()
        if key
        not in {
            "AKASH_API_KEY",
            "BARGE_LIVE",
            "BARGE_CONFIG",
            "BARGE_STATE_DIR",
        }
    }
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    env["HOME"] = str(home)
    env["BARGE_NO_UPDATE_CHECK"] = "1"
    code = (
        "import json\n"
        "from barge.surfaces.cli.main import main\n"
        "raise SystemExit(main(['doctor', '--json']))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )

    assert proc.returncode == 2
    payload = json.loads(proc.stdout)
    assert payload["outcome"] == "invalid_input"
    assert payload["exit_code"] == 2
    assert "cannot read config file" in payload["message"]


def test_init_survives_broken_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "config.toml"
    monkeypatch.setattr(cli_main, "make_env", _raise_invalid)

    code, _, err = _run_main(["init", "--config-path", str(target)])

    assert code == 0
    assert err == ""
    assert "budget_usd_per_day = 10.0" in target.read_text()


def test_uninstall_recovers_when_config_is_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    monkeypatch.setenv("BARGE_STATE_DIR", str(state))
    monkeypatch.setattr(cli_main, "make_env", _raise_invalid)
    monkeypatch.setattr(store_config, "load_settings", _raise_invalid_settings)

    with patch("barge.workflows.write.account.uninstall", return_value=ok({})) as uninstall:
        code, _, _ = _run_main(["uninstall", "--purge", "--yes"])

    assert code == 0
    uninstall.assert_called_once_with(state, True)


def test_uninstall_purge_without_yes_stays_blocked_on_broken_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BARGE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(cli_main, "make_env", _raise_invalid)
    monkeypatch.setattr(store_config, "load_settings", _raise_invalid_settings)

    with patch("barge.workflows.write.account.uninstall", return_value=ok({})) as uninstall:
        code, _, err = _run_main(["uninstall", "--purge"])

    assert code == 2
    assert uninstall.call_count == 0
    assert "pass --yes" in err


def test_doctor_repair_recovers_when_config_is_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    monkeypatch.setenv("BARGE_STATE_DIR", str(state))
    monkeypatch.setattr(cli_main, "make_env", _raise_invalid)
    monkeypatch.setattr(store_config, "load_settings", _raise_invalid_settings)

    with patch("barge.workflows.write.account.repair", return_value=ok({})) as repair:
        code, _, _ = _run_main(["doctor", "--repair"])

    assert code == 0
    repair.assert_called_once_with(state, None)


# D-14: every user-supplied token in a remote shell command is shell quoted.


def test_lora_recipe_quotes_the_script_name() -> None:
    lora = _load_recipe("lora.py")
    script = "/tmp/my lora's script.py"
    args = argparse.Namespace(
        gpu="a100",
        persist="10Gi",
        hours=1.0,
        max_usd_hr=1.0,
        budget=1.0,
        script=script,
        out_dir="./lora-out",
    )

    _, cmd, _ = lora.build_plan(args)

    _shell_parses(cmd)
    assert shlex.quote(Path(script).name) in cmd


def test_eval_recipe_quotes_the_script_name() -> None:
    recipe = _load_recipe("eval.py")
    script = "/tmp/my eval's script.py"
    args = argparse.Namespace(
        gpu="a100",
        hours=1.0,
        max_usd_hr=1.0,
        budget=1.0,
        script=script,
        out_file="./metrics.json",
    )

    _, _, cmd, _ = recipe.build_plan(args)

    _shell_parses(cmd)
    assert shlex.quote(Path(script).name) in cmd


def test_whisper_recipe_quotes_model_and_audio_for_shell_and_python() -> None:
    recipe = _load_recipe("whisper.py")
    model = "org/it's-model"
    audio = "/tmp/my audio's.wav"
    args = argparse.Namespace(
        gpu="rtx4090",
        hours=1.0,
        max_usd_hr=1.0,
        budget=1.0,
        model=model,
        audio=audio,
        out_dir="./transcripts",
    )

    _, _, cmd, _ = recipe.build_plan(args)

    _shell_parses(cmd)
    parts = shlex.split(cmd)
    code = parts[parts.index("-c") + 1]
    ast.parse(code)
    assert json.dumps(model) in code
    assert json.dumps(f"/w/input/{Path(audio).name}") in code


def test_sweep_recipe_quotes_script_and_learning_rate() -> None:
    recipe = _load_recipe("sweep.py")
    script = "/tmp/my sweep's script.py"
    lr = "1e-4;touch /tmp/barge-pwned"
    args = argparse.Namespace(
        gpu="a100",
        hours=1.0,
        max_usd_hr=1.0,
        budget=1.0,
        script=script,
        lrs=f"{lr},3e-4",
        out_dir="./sweep-out",
    )

    _, jobs = recipe.build_plan(args)

    assert len(jobs) == 2
    for _, cmd, _ in jobs:
        _shell_parses(cmd)
    assert shlex.quote(Path(script).name) in jobs[0][1]
    assert shlex.quote(lr) in jobs[0][1]


def test_serve_recipe_quotes_model_and_client_script() -> None:
    recipe = _load_recipe("serve.py")
    model = "org/model; touch /tmp/barge-pwned"
    client_script = "/tmp/my client's script.py"
    args = argparse.Namespace(
        gpu="a100",
        hours=1.0,
        max_usd_hr=1.0,
        budget=1.0,
        model=model,
        client_script=client_script,
        out_file="./responses.jsonl",
    )

    plan = recipe.build_plan(args)

    _shell_parses(str(plan["serve_cmd"]))
    _shell_parses(str(plan["client_cmd"]))
    assert shlex.quote(model) in str(plan["serve_cmd"])
    assert shlex.quote(Path(client_script).name) in str(plan["client_cmd"])
