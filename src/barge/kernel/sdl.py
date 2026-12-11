from __future__ import annotations

import base64
import json
import re

from .ids import RunId
from .spec import ANY_GPU, DEFAULT_GPU_MODELS, BoxSpec
from .tags import RUN_ID_ENV, placement_name

AGENT_PORT = 8000
VENV_DIRS = ("/opt/venv", "/venv", "/.venv", "/app/.venv", "/opt/conda")


def split_gpu_model(model: str) -> tuple[str, str | None]:
    name, _, raw = model.partition(":")
    if not raw:
        return name, None
    match = re.fullmatch(r"([0-9]+)([a-z]*)", raw, re.IGNORECASE)
    if match is None:
        return name, None
    unit = (match.group(2) or "gi").lower()
    if unit not in ("gi", "mi", "ti"):
        return name, None
    suffix = {"gi": "Gi", "mi": "Mi", "ti": "Ti"}[unit]
    return name, f"{int(match.group(1))}{suffix}"


def _gpu_models(models: list[str]) -> str:
    lines = []
    for model in models:
        name, ram = split_gpu_model(model)
        entry = f"                - model: {name}"
        if ram is not None:
            entry += f"\n                  ram: {ram}"
        lines.append(entry)
    return "\n".join(lines)


def boot_script(agent_source: bytes) -> str:
    agent_b64 = base64.b64encode(agent_source).decode()
    dirs = " ".join(VENV_DIRS)
    return (
        "findpy() { command -v python3 || command -v python || "
        f'for d in "${{VIRTUAL_ENV:-/nonexistent}}" {dirs}; do for n in python3 python; do '
        '[ -x "$d/bin/$n" ] && echo "$d/bin/$n" && return; done; done; }; '
        'R=${BOX_ROOT:-/w}; mkdir -p "$R" 2>/dev/null; [ -w "$R" ] || R=/tmp/w; '
        'mkdir -p "$R" && cd "$R" && '
        f"echo {agent_b64} | base64 -d > box_server.py; "
        "PY=`findpy`; "
        'if [ -z "$PY" ] && [ -n "$BOX_SETUP" ]; then sh -c "$BOX_SETUP"; BOX_SETUP_DONE=1; '
        "export BOX_SETUP_DONE; PY=`findpy`; fi; "
        'if [ -z "$PY" ]; then echo "barge: no python3 or python in this image" >&2; '
        "exec sleep 2147483647; fi; "
        'BOX_ROOT="$R" exec "$PY" box_server.py'
    )


def render(
    spec: BoxSpec,
    *,
    token: str,
    run: RunId | None,
    uact_ceiling: int,
    agent_source: bytes,
    defer_setup: bool = False,
) -> str:
    boot = boot_script(agent_source)
    setup_env = f"\n      - {json.dumps('BOX_SETUP=' + spec.setup)}" if spec.setup else ""
    if defer_setup and spec.setup:
        setup_env += "\n      - BOX_SETUP_DEFER=1"
    gpu = ""
    if spec.gpus:
        models_list = list(spec.gpu_models)
        if not models_list or models_list == [ANY_GPU]:
            models_list = list(DEFAULT_GPU_MODELS)
        models = _gpu_models(models_list)
        gpu = f"""
        gpu:
          units: {spec.gpus}
          attributes:
            vendor:
              nvidia:
{models}"""
    if spec.persist:
        store = f"""
          - size: {spec.disk}
          - name: data
            size: {spec.persist}
            attributes:
              persistent: true
              class: beta3"""
        params = """
    params:
      storage:
        data:
          mount: /w"""
    else:
        store, params = f"\n          size: {spec.disk}", ""
    ceiling = spec.max_uact or uact_ceiling
    cpu = int(spec.cpu) if float(spec.cpu).is_integer() else spec.cpu
    placement = placement_name(run)
    return f"""version: "2.0"
services:
  box:
    image: {spec.image}
    command:
      - sh
      - -c
    args:
      - {json.dumps(boot)}
    env:
      - BOX_TOKEN={token}
      - BOX_PORT={AGENT_PORT}
      - {RUN_ID_ENV}={run or "none"}{setup_env}
    expose:
      - port: {AGENT_PORT}
        as: 80
        to:
          - global: true{params}
profiles:
  compute:
    box:
      resources:
        cpu:
          units: {cpu}
        memory:
          size: {spec.mem}
        storage:{store}{gpu}
  placement:
    {placement}:
      pricing:
        box:
          denom: uact
          amount: {ceiling}
deployment:
  box:
    {placement}:
      profile: box
      count: 1
"""


def boot_verdict(running_since: float | None, now: float, grace_s: float) -> str:
    if running_since is None or now - running_since < grace_s:
        return ""
    return (
        f"the container has been running for {round(now - running_since)}s with no answer "
        "from the barge agent. That wait covers --setup, so the image is the problem, not "
        "the provider. It needs python3 (or python) and sh. If python is missing, pass "
        '--setup "apt-get update && apt-get install -y python3" (Debian or Ubuntu) or '
        '--setup "apk add --no-cache python3" (Alpine)'
    )
