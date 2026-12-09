"""Serve a model with vllm on localhost:8081, run a client job, kill server, and close."""

from __future__ import annotations

import argparse
import json
import shlex
import time
from pathlib import Path

from barge import Box, BoxSpec
from barge.kernel.outcome import JobFailed
from barge.kernel.presets import apply_preset, resolve_preset

SERVE_PORT = 8081
HEALTH_ATTEMPTS = 60
HEALTH_PAUSE_S = 5.0


def wait_for_health(box: Box, health_cmd: str) -> bool:
    """Poll the health endpoint until it answers 0.

    `Box.sh` raises `JobFailed` while vLLM is still booting, so a failing
    probe is a normal retry, not an error.
    """
    for _ in range(HEALTH_ATTEMPTS):
        try:
            probe = box.sh(health_cmd, timeout=10.0)
        except JobFailed:
            time.sleep(HEALTH_PAUSE_S)
            continue
        if probe.get("code") == 0:
            return True
        time.sleep(HEALTH_PAUSE_S)
    return False


def build_plan(args: argparse.Namespace) -> dict[str, object]:
    preset = resolve_preset("vllm")
    base = BoxSpec(
        gpu_models=tuple(args.gpu.split(",")),
        gpus=preset.default_gpus,
        cpu=8.0,
        mem=preset.default_mem,
        disk=preset.default_disk,
        hours=args.hours,
        max_usd_hr=args.max_usd_hr,
        budget_usd=args.budget,
    )
    spec = apply_preset(base, "vllm")
    serve_cmd = f"vllm serve {shlex.quote(args.model)} --host 127.0.0.1 --port {SERVE_PORT}"
    health_cmd = f"curl -sf http://127.0.0.1:{SERVE_PORT}/health"
    client_script = Path(args.client_script).name
    client_cmd = (
        f"python3 {shlex.quote(client_script)} "
        f"--base http://127.0.0.1:{SERVE_PORT} --out /w/responses.jsonl"
    )
    return {
        "spec": spec,
        "serve_cmd": serve_cmd,
        "health_cmd": health_cmd,
        "client_script": client_script,
        "client_cmd": client_cmd,
        "gets": [f"responses.jsonl:{args.out_file}"],
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Serve vLLM on localhost:8081 and run a client job"
    )
    parser.add_argument("--box", default="vllm-serve")
    parser.add_argument("--gpu", default="a100,h100")
    parser.add_argument("--model", default="Qwen/Qwen2.5-7B-Instruct")
    parser.add_argument("--client-script", default="client.py")
    parser.add_argument("--out-file", default="./responses.jsonl")
    parser.add_argument("--hours", type=float, default=2.0)
    parser.add_argument("--max-usd-hr", type=float, default=1.5)
    parser.add_argument("--budget", type=float, default=2.5)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    plan = build_plan(args)
    spec = plan["spec"]
    assert isinstance(spec, BoxSpec)
    if args.dry_run:
        print(
            json.dumps(
                {
                    "recipe": "serve",
                    "box": args.box,
                    "port": SERVE_PORT,
                    "spec": spec.to_dict(),
                    "serve_cmd": plan["serve_cmd"],
                    "health_cmd": plan["health_cmd"],
                    "client_cmd": plan["client_cmd"],
                    "gets": plan["gets"],
                },
                indent=2,
            )
        )
        return 0

    box = Box(args.box, spec, say=print).open()
    server = None
    try:
        box.put(args.client_script, str(plan["client_script"]))
        server = box.run("serve", str(plan["serve_cmd"]), resume=True)
        if not wait_for_health(box, str(plan["health_cmd"])):
            raise RuntimeError("vLLM did not become healthy on port 8081")
        client = box.run("client", str(plan["client_cmd"]))
        gets = plan["gets"]
        assert isinstance(gets, list)
        outcome = client.wait(gets=gets, close=False)
        print(json.dumps(outcome.to_json(), indent=2))
    finally:
        if server is not None:
            server.kill()
        box.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
