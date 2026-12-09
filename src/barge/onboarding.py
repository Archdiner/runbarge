from __future__ import annotations

import getpass
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from dataclasses import replace
from pathlib import Path
from typing import Any

from . import __version__
from .backends.akash import AkashBackend
from .config import Config
from .core.job import Box
from .errors import AkashError, BargeError, NoBid, StartFailed

SERVICE = "barge"
USER = "akash"
SKILL_SECTION = "## Barge"

SKILL = """---
name: barge
description: Rent Akash GPUs and run jobs with the barge CLI.
---

# barge

`barge up` and `barge run` rent a box and require `--max-usd-hr`. `exec`,
`put`, `get`, `sh`, `logs`, `job`, `jobs`, `kill`, `wait`, `cost`, `status`
and `down` attach to an existing box and never spend.

```bash
barge up NAME --gpu a100,h100 --hours 3 --max-usd-hr 1.0 --persist 50Gi
barge put NAME data.tgz
barge exec NAME train --resume "python train.py"
barge wait NAME train --get out/:./out --down
barge ls
```

Always pass `--hours` and `--max-usd-hr`. Use `--persist` for anything over a
few minutes. `exec --resume` reruns the same command after a restart, so the
job must be safe to rerun. Use `wait --get --down` so the box closes as soon
as outputs are safe. Run `ls` before saying nothing is running. Never close a
deployment barge did not create.

`barge down NAME` works while a box is still starting. `barge cost` with no
name shows today's spend, including starts that never got ready. When there is
no acceptable offer, the error lists the reason and the flags to try next. If
the container runs but barge's agent never answers, the image is the problem
(it needs `sh` and `python3` or `python`), so do not retry other providers.

Serving: `barge exec NAME serve --resume "vllm serve ... --port 8081"`, then
`barge job NAME serve`, `barge sh NAME 'curl -sf localhost:8081/health'`, run
clients with `exec`, `barge kill NAME serve`, then `down`. A server never
exits, so do not `wait` on it.
"""


def stored_key() -> str:
    try:
        import keyring

        return keyring.get_password(SERVICE, USER) or ""
    except Exception:
        return ""


def store_key(key: str) -> None:
    import keyring

    keyring.set_password(SERVICE, USER, key)


def delete_key() -> bool:
    try:
        import keyring

        if keyring.get_password(SERVICE, USER):
            keyring.delete_password(SERVICE, USER)
            return True
    except Exception:
        pass
    return False


def key_source(cfg: Config) -> str:
    if os.environ.get("AKASH_API_KEY"):
        return "AKASH_API_KEY"
    if stored_key():
        return "keyring"
    if cfg.api_key:
        return "config"
    return "missing"


def validate(key: str, cfg: Config) -> tuple[bool, str, float | None]:
    test = replace(cfg, api_key=key)
    try:
        backend = AkashBackend(test)
        backend.api("GET", "/deployments?limit=1")
        return True, "key accepted", backend.balance()
    except AkashError as exc:
        return False, str(exc), None
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}", None


def login(cfg: Config, key: str | None = None) -> dict[str, Any]:
    env_key = os.environ.get("AKASH_API_KEY", "")
    if env_key and not key:
        ok, message, balance = validate(env_key, cfg)
        if not ok:
            raise BargeError(f"AKASH_API_KEY was rejected: {message}")
        return {
            "source": "AKASH_API_KEY",
            "stored": False,
            "valid": True,
            "balance_usd": balance,
        }
    key = key or getpass.getpass("Akash API key (hidden): ").strip()
    if not key:
        raise BargeError("no key entered")
    ok, message, balance = validate(key, cfg)
    if not ok:
        raise BargeError(f"key rejected: {message}")
    store_key(key)
    return {
        "source": "keyring",
        "stored": True,
        "valid": True,
        "balance_usd": balance,
    }


def network_ok() -> bool:
    request = urllib.request.Request(
        "https://console-api.akash.network/v1/deployments",
        headers={"User-Agent": "barge/0.1"},
    )
    try:
        urllib.request.urlopen(request, timeout=10)
        return True
    except urllib.error.HTTPError:
        return True
    except Exception:
        return False


def doctor(cfg: Config) -> dict[str, Any]:
    source = key_source(cfg)
    result: dict[str, Any] = {
        "version": __version__,
        "key_source": source,
        "key_valid": False,
        "balance_usd": None,
        "network": network_ok(),
        "active": 0,
        "ours": 0,
        "next": [],
    }
    if source == "missing":
        result["next"].append(
            "run `barge login` (or set AKASH_API_KEY) to add an Akash Console API key"
        )
        if not result["network"]:
            result["next"].append(
                "cannot reach https://console-api.akash.network on 443; check the network"
            )
        return result
    try:
        backend = AkashBackend(cfg)
        backend.api("GET", "/deployments?limit=1")
        result["key_valid"] = True
        result["network"] = True
        result["balance_usd"] = backend.balance()
        active = backend.list_active()
        result["active"] = len(active)
    except AkashError as exc:
        if exc.status in (401, 403):
            result["next"].append(
                "the key is rejected; create a new key at "
                "https://console.akash.network and run `barge login`"
            )
        elif exc.status == 0:
            result["next"].append(
                "cannot reach https://console-api.akash.network on 443; check the network"
            )
        else:
            result["next"].append(f"the Console API returned {exc.status}: {exc.message}")
        return result
    if result["balance_usd"] is not None and result["balance_usd"] < 1:
        result["next"].append(
            "balance is low; add a card or top up at https://console.akash.network"
        )
    try:
        from .core.state import State

        result["ours"] = sum(1 for data in State(cfg).all() if not data.get("closed"))
    except Exception:
        pass
    if result["ours"]:
        result["next"].append(
            f"{result['ours']} tracked box(es) still open; run `barge ls` and `barge down NAME`"
        )
    return result


def skill_install(root: Path, force: bool = False) -> dict[str, str]:
    root = root.resolve()
    written: dict[str, str] = {}
    skill_path = root / ".claude" / "skills" / "barge" / "SKILL.md"
    if force or not skill_path.exists():
        skill_path.parent.mkdir(parents=True, exist_ok=True)
        skill_path.write_text(SKILL)
        written["skill"] = str(skill_path)
    else:
        written["skill"] = f"{skill_path} (unchanged)"
    if root.name == "opencode" and (root / "skills").is_dir():
        opencode_path = root / "skills" / "barge" / "SKILL.md"
        if force or not opencode_path.exists():
            opencode_path.parent.mkdir(parents=True, exist_ok=True)
            opencode_path.write_text(SKILL)
            written["opencode"] = str(opencode_path)
        else:
            written["opencode"] = f"{opencode_path} (unchanged)"
    agents_path = root / "AGENTS.md"
    if agents_path.exists():
        text = agents_path.read_text()
        if SKILL_SECTION not in text:
            agents_path.write_text(text.rstrip() + "\n\n" + SKILL_SECTION + "\n\n" + SKILL)
            written["agents"] = str(agents_path)
        else:
            written["agents"] = f"{agents_path} (unchanged)"
    else:
        agents_path.write_text(f"# Agent notes\n\n{SKILL_SECTION}\n\n{SKILL}")
        written["agents"] = str(agents_path)
    return written


def trial_model(backend: AkashBackend) -> str | None:
    try:
        data = backend.api("GET", "/trial-gpu-availability").get("data", [])
    except Exception:
        return None
    for item in data:
        if int(item.get("freeUnits") or 0) > 0:
            return str(item.get("model") or "")
    return None


def demo(cfg: Config) -> dict[str, Any]:
    backend = AkashBackend(cfg)
    model = trial_model(backend)
    trial = bool(model)
    script = (
        "import json, platform, shutil, subprocess\n"
        "gpu = None\n"
        "if shutil.which('nvidia-smi'):\n"
        "    gpu = subprocess.run(['nvidia-smi','--query-gpu=name',"
        "'--format=csv,noheader'], capture_output=True, text=True).stdout.strip()\n"
        "info = {'ok': True, 'python': platform.python_version(), 'gpu': gpu}\n"
        "open('demo.json','w').write(json.dumps(info))\n"
        "print(json.dumps(info))\n"
    )
    with tempfile.TemporaryDirectory() as tmp:
        local_script = Path(tmp) / "demo.py"
        local_script.write_text(script)
        local_out = Path(tmp) / "demo.json"
        kwargs: dict[str, Any] = {
            "gpus": 1 if trial else 0,
            "image": "python:3.12-slim",
            "hours": 1,
            "persist": "1Gi",
            "max_usd_hr": 0.6 if trial else 0.05,
        }
        if trial:
            kwargs["gpu"] = [model]
        name = "demo-" + os.urandom(3).hex()
        try:
            box = Box(name=name, cfg=cfg, **kwargs)
            with box:
                box.put(str(local_script), "demo.py")
                job = box.run("demo", "python demo.py")
                code = job.wait(get=[f"demo.json:{local_out}"], down=True, every=2)
        except (NoBid, StartFailed):
            if not trial:
                raise
            kwargs = {
                "gpus": 0,
                "image": "python:3.12-slim",
                "hours": 1,
                "persist": "1Gi",
                "max_usd_hr": 0.05,
            }
            name = "demo-" + os.urandom(3).hex()
            box = Box(name=name, cfg=cfg, **kwargs)
            with box:
                box.put(str(local_script), "demo.py")
                job = box.run("demo", "python demo.py")
                code = job.wait(get=[f"demo.json:{local_out}"], down=True, every=2)
            trial = False
        output = local_out.read_text() if local_out.exists() else ""
        return {
            "trial_gpu": trial,
            "gpu": box.handle.gpu if box.handle else None,
            "provider": box.handle.provider if box.handle else None,
            "exit": code,
            "output": output,
            "cost_usd": box.last_cost,
            "wall_s": (box.receipt or {}).get("wall_s"),
            "funding": (box.receipt or {}).get("funding", "unknown"),
            "box": name,
        }


def update(quiet: bool = False) -> int:
    import importlib.util

    has_pip = importlib.util.find_spec("pip") is not None
    if has_pip:
        command = [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--no-cache-dir",
            "--upgrade",
            "runbarge",
        ]
    elif "pipx" in sys.prefix and shutil.which("pipx"):
        command = ["pipx", "upgrade", "--pip-args=--no-cache-dir", "runbarge"]
    elif "uv" in sys.prefix and shutil.which("uv"):
        command = ["uv", "tool", "upgrade", "--no-cache", "runbarge"]
    else:
        print(
            "barge was installed without pip in this environment. Upgrade with one of:",
            file=sys.stderr,
        )
        print("  pipx upgrade runbarge", file=sys.stderr)
        print("  uv tool upgrade runbarge", file=sys.stderr)
        return 1
    if quiet:
        return subprocess.run(command, capture_output=True).returncode
    print(" ".join(command))
    return subprocess.run(command).returncode


def uninstall(cfg: Config, purge: bool) -> dict[str, Any]:
    key = delete_key()
    state = False
    if purge and cfg.state_dir.exists():
        shutil.rmtree(cfg.state_dir)
        state = True
    return {"keyring_removed": key, "state_removed": state, "state_dir": str(cfg.state_dir)}
