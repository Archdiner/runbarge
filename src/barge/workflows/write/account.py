from __future__ import annotations

import importlib.util
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ...akash.console import Console
from ...akash.ops import DefinitiveError, TransientError, retry
from ...akash.transport import Transport
from ...kernel.budget import ExecutionBudget
from ...kernel.ids import BoxName, InstallId
from ...kernel.outcome import (
    AkashRejected,
    DeadlineExceeded,
    InvalidInput,
    NoOffer,
    Outcome,
    StartFailed,
    ok,
)
from ...kernel.spec import BoxSpec
from ...kernel.version import is_newer
from ...store import config as store_config
from ...store.files import atomic_write, read_json, remove_tree, write_json
from ...store.open import repair as store_repair
from ..env import WriteEnv
from ..pypi import fetch_latest
from .fleet import run
from .skill import SKILL, SKILL_SECTION

UPDATE_CACHE = "update-check.json"
UPDATE_SEEN = "update-seen.json"
UPDATE_TTL_S = 6 * 3600
WEEK_S = 7 * 86400


def validate_key(transport: Transport, key: str, budget: ExecutionBudget) -> float | None:
    console = Console(transport, key)
    try:
        retry(console.active(), budget.within(60))
        return retry(console.balance_usd(), budget.within(15))
    except DefinitiveError as exc:
        raise AkashRejected(f"key rejected: {exc}", ["barge login"]) from None


def login(env: WriteEnv, key: str, from_env: bool, budget: ExecutionBudget) -> Outcome:
    if not key:
        raise InvalidInput("no key entered")
    balance = validate_key(env.transport, key, budget)
    if not from_env:
        store_config.store_keyring_key(key)
    return ok(
        {
            "source": "AKASH_API_KEY" if from_env else "keyring",
            "stored": not from_env,
            "valid": True,
            "balance_usd": balance,
        },
        "key valid",
    )


def repair(root: Path, explicit: InstallId | None) -> Outcome:
    return ok(store_repair(root, explicit), "state repaired")


def skill_install(root: Path, force: bool) -> Outcome:
    root = root.resolve()
    written: dict[str, str] = {}
    skill_path = root / ".claude" / "skills" / "barge" / "SKILL.md"
    if force or not skill_path.exists():
        atomic_write(skill_path, SKILL.encode(), 0o644)
        written["skill"] = str(skill_path)
    else:
        written["skill"] = f"{skill_path} (unchanged)"
    if root.name == "opencode" and (root / "skills").is_dir():
        opencode_path = root / "skills" / "barge" / "SKILL.md"
        if force or not opencode_path.exists():
            atomic_write(opencode_path, SKILL.encode(), 0o644)
            written["opencode"] = str(opencode_path)
        else:
            written["opencode"] = f"{opencode_path} (unchanged)"
    agents_path = root / "AGENTS.md"
    if agents_path.exists():
        text = agents_path.read_text()
        if SKILL_SECTION not in text:
            atomic_write(
                agents_path, (text.rstrip() + f"\n\n{SKILL_SECTION}\n\n{SKILL}").encode(), 0o644
            )
            written["agents"] = str(agents_path)
        else:
            written["agents"] = f"{agents_path} (unchanged)"
    else:
        atomic_write(agents_path, f"# Agent notes\n\n{SKILL_SECTION}\n\n{SKILL}".encode(), 0o644)
        written["agents"] = str(agents_path)
    return ok(written)


def cached_latest(env: WriteEnv, timeout: float, env_vars: Mapping[str, str]) -> str | None:
    if env_vars.get("BARGE_NO_UPDATE_CHECK"):
        return None
    path = env.root / UPDATE_CACHE
    data = read_json(path)
    cached = str(data.get("version") or "") or None if isinstance(data, dict) else None
    if isinstance(data, dict) and env.clock.now() - float(data.get("checked") or 0) < UPDATE_TTL_S:
        return cached
    latest = fetch_latest(env.transport, timeout)
    if latest is None:
        return cached
    write_json(path, {"version": latest, "checked": env.clock.now()})
    return latest


def session_key(env_vars: Mapping[str, str]) -> str:
    explicit = env_vars.get("BARGE_SESSION_ID")
    if explicit:
        return explicit
    try:
        return f"sid:{os.getsid(0)}"
    except OSError:
        return f"ppid:{os.getppid()}"


def update_notice(env: WriteEnv, env_vars: Mapping[str, str]) -> str | None:
    latest = cached_latest(env, 1.5, env_vars)
    if not latest or not is_newer(latest, env.version):
        return None
    path = env.root / UPDATE_SEEN
    loaded = read_json(path)
    seen: dict[str, Any] = loaded if isinstance(loaded, dict) else {}
    key = session_key(env_vars)
    current = seen.get(key)
    if isinstance(current, dict) and current.get("version") == latest:
        return None
    now = env.clock.now()
    seen = {
        name: entry
        for name, entry in seen.items()
        if isinstance(entry, dict) and now - float(entry.get("at") or 0) < WEEK_S
    }
    seen[key] = {"at": now, "version": latest}
    write_json(path, seen)
    return f"barge {env.version}: {latest} is available. Run `barge update`"


def upgrade_command() -> list[str] | None:
    if importlib.util.find_spec("pip") is not None:
        return [sys.executable, "-m", "pip", "install", "--no-cache-dir", "--upgrade", "runbarge"]
    if "pipx" in sys.prefix and shutil.which("pipx"):
        return ["pipx", "upgrade", "--pip-args=--no-cache-dir", "runbarge"]
    if "uv" in sys.prefix and shutil.which("uv"):
        return ["uv", "tool", "upgrade", "--no-cache", "runbarge"]
    return None


def installed_version() -> str | None:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("runbarge")
    except PackageNotFoundError:
        return None


def update(env: WriteEnv, check: bool, env_vars: Mapping[str, str]) -> Outcome:
    current = env.version
    latest = cached_latest(
        env, 5.0, {k: v for k, v in env_vars.items() if k != "BARGE_NO_UPDATE_CHECK"}
    )
    available = bool(latest and is_newer(latest, current))
    data: dict[str, Any] = {
        "current": current,
        "latest": latest,
        "update_available": available,
        "checked": check,
        "updated": False,
    }
    if latest is None:
        env.say(f"current {current}; could not reach PyPI")
    elif available:
        env.say(f"current {current}, latest {latest}")
    else:
        env.say(f"current {current} (up to date)")
    if check or (latest is not None and not available):
        return ok(data, "update available: run `barge update`" if available else "up to date")
    command = upgrade_command()
    if command is None:
        raise StartFailed(
            "barge was installed without pip in this environment",
            ["pipx upgrade runbarge", "uv tool upgrade runbarge"],
            data,
        )
    env.say("running " + " ".join(command))
    started = env.clock.now()
    rc = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if rc.stdout:
        env.say(rc.stdout.rstrip())
    data["seconds"] = round(env.clock.now() - started, 1)
    data["command"] = command
    data["installed"] = installed_version()
    moved = bool(
        latest
        and rc.returncode == 0
        and (data["installed"] is None or not is_newer(latest, data["installed"]))
    )
    data["updated"] = moved
    if moved:
        return ok(data, f"installed {data['installed'] or 'unknown'}")
    raise StartFailed(
        f"the installer left {data['installed'] or current}",
        ["uv tool install runbarge@latest"],
        data,
    )


def uninstall(state_dir: Path, purge: bool) -> Outcome:
    key = store_config.delete_keyring_key()
    state = remove_tree(state_dir) if purge else False
    return ok(
        {"keyring_removed": key, "state_removed": state, "state_dir": str(state_dir)},
        "package left installed; remove it with `pip uninstall runbarge`",
    )


DEMO_SCRIPT = (
    "import json, platform, shutil, subprocess\n"
    "gpu = None\n"
    "if shutil.which('nvidia-smi'):\n"
    "    gpu = subprocess.run(['nvidia-smi','--query-gpu=name',"
    "'--format=csv,noheader'], capture_output=True, text=True).stdout.strip()\n"
    "info = {'ok': True, 'python': platform.python_version(), 'gpu': gpu}\n"
    "open('demo.json','w').write(json.dumps(info))\n"
    "print(json.dumps(info))\n"
)


def _trial_model(env: WriteEnv, budget: ExecutionBudget) -> str | None:
    console = env.console()
    try:
        resp = console.transport.send(
            "GET",
            console.base + "/trial-gpu-availability",
            timeout=min(20.0, budget.remaining()),
            headers={"x-api-key": console.key},
        )
    except (TransientError, DefinitiveError):
        return None
    data = resp.json()
    for item in (data or {}).get("data", []) if isinstance(data, dict) else []:
        if isinstance(item, dict) and int(item.get("freeUnits") or 0) > 0:
            return str(item.get("model") or "") or None
    return None


def demo(env: WriteEnv, budget: ExecutionBudget) -> Outcome:
    model = _trial_model(env, budget)
    with tempfile.TemporaryDirectory() as tmp:
        script = Path(tmp) / "demo.py"
        atomic_write(script, DEMO_SCRIPT.encode(), 0o644)
        out = Path(tmp) / "demo.json"
        shapes = []
        if model:
            shapes.append(
                BoxSpec(
                    gpu_models=(model,),
                    gpus=1,
                    image="python:3.12-slim",
                    hours=1,
                    persist="1Gi",
                    max_usd_hr=0.6,
                )
            )
        shapes.append(
            BoxSpec(
                gpus=0,
                cpu=1,
                mem="1Gi",
                disk="2Gi",
                image="python:3.12-slim",
                hours=1,
                persist="1Gi",
                max_usd_hr=0.05,
            )
        )
        last: Exception | None = None
        for spec in shapes:
            name = BoxName("demo-" + secrets.token_hex(3))
            try:
                result = run(
                    env,
                    name,
                    spec,
                    [f"{script}:demo.py"],
                    "python demo.py",
                    [f"demo.json:{out}"],
                    False,
                    2.0,
                    20.0,
                    budget,
                )
            except (NoOffer, StartFailed, DeadlineExceeded) as exc:
                last = exc
                continue
            data = dict(result.data)
            data["trial_gpu"] = bool(spec.gpus)
            data["output"] = out.read_text() if out.exists() else ""
            return ok(data, "demo finished")
        assert last is not None
        raise last
