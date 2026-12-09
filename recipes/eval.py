"""Batch evaluation recipe with checksum-verified output retrieval."""

from __future__ import annotations

import argparse
import json
import shlex
from pathlib import Path

from barge import BoxSpec, run
from barge.kernel.presets import apply_preset


def build_plan(args: argparse.Namespace) -> tuple[BoxSpec, list[str], str, list[str]]:
    base = BoxSpec(
        gpu_models=tuple(args.gpu.split(",")),
        gpus=1,
        cpu=8.0,
        mem="32Gi",
        disk="50Gi",
        hours=args.hours,
        max_usd_hr=args.max_usd_hr,
        budget_usd=args.budget,
    )
    spec = apply_preset(base, "pytorch")
    script_name = Path(args.script).name
    puts = [f"{args.script}:{script_name}"]
    cmd = (
        "mkdir -p /w/eval_out && "
        f"python3 {shlex.quote(script_name)} --out /w/eval_out/metrics.json && "
        "test -s /w/eval_out/metrics.json"
    )
    gets = [f"eval_out/metrics.json:{args.out_file}"]
    return spec, puts, cmd, gets


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run a one-shot batch eval and fetch verified JSON"
    )
    parser.add_argument("--box", default="eval-run")
    parser.add_argument("--gpu", default="rtx4090,a100")
    parser.add_argument("--hours", type=float, default=1.0)
    parser.add_argument("--max-usd-hr", type=float, default=0.8)
    parser.add_argument("--budget", type=float, default=0.8)
    parser.add_argument("--script", default="eval_model.py")
    parser.add_argument("--out-file", default="./metrics.json")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    spec, puts, cmd, gets = build_plan(args)
    if args.dry_run:
        print(
            json.dumps(
                {
                    "recipe": "eval",
                    "box": args.box,
                    "spec": spec.to_dict(),
                    "puts": puts,
                    "cmd": cmd,
                    "gets": gets,
                },
                indent=2,
            )
        )
        return 0

    outcome = run(spec, cmd, puts=puts, gets=gets, name=args.box, say=print)
    print(json.dumps(outcome.to_json(), indent=2))
    return outcome.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
