"""LoRA fine-tuning recipe using persistent storage and $BARGE_CKPT."""

from __future__ import annotations

import argparse
import json
import shlex
from pathlib import Path

from barge import Box, BoxSpec
from barge.kernel.presets import apply_preset


def build_plan(args: argparse.Namespace) -> tuple[BoxSpec, str, list[str]]:
    base = BoxSpec(
        gpu_models=tuple(args.gpu.split(",")),
        gpus=1,
        cpu=8.0,
        mem="32Gi",
        disk="50Gi",
        persist=args.persist,
        hours=args.hours,
        max_usd_hr=args.max_usd_hr,
        budget_usd=args.budget,
    )
    spec = apply_preset(base, "pytorch")
    script_name = shlex.quote(Path(args.script).name)
    cmd = (
        "export BARGE_CKPT=/w/checkpoints/lora; "
        'mkdir -p "$BARGE_CKPT" /w/out; '
        'if [ -f "$BARGE_CKPT/latest.pt" ]; then '
        'echo "resuming from $BARGE_CKPT/latest.pt"; '
        "fi; "
        f'python3 {script_name} --ckpt "$BARGE_CKPT" --out /w/out/lora-adapter'
    )
    gets = [f"out/lora-adapter:{args.out_dir}"]
    return spec, cmd, gets


def main() -> int:
    parser = argparse.ArgumentParser(
        description="LoRA fine-tune on Akash with persistent checkpoints"
    )
    parser.add_argument("--box", default="lora-run")
    parser.add_argument("--gpu", default="a100,h100")
    parser.add_argument("--persist", default="100Gi")
    parser.add_argument("--hours", type=float, default=4.0)
    parser.add_argument("--max-usd-hr", type=float, default=1.5)
    parser.add_argument("--budget", type=float, default=5.0)
    parser.add_argument("--script", default="train_lora.py")
    parser.add_argument("--out-dir", default="./lora-adapter")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    spec, cmd, gets = build_plan(args)
    if args.dry_run:
        print(
            json.dumps(
                {
                    "recipe": "lora",
                    "box": args.box,
                    "spec": spec.to_dict(),
                    "cmd": cmd,
                    "gets": gets,
                },
                indent=2,
            )
        )
        return 0

    with Box(args.box, spec, say=print) as box:
        box.put(args.script, Path(args.script).name)
        job = box.run("lora", cmd, resume=True)
        outcome = job.wait(gets=gets, close=False, every=30.0)
        print(json.dumps(outcome.to_json(), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
