"""Multi-job hyperparameter sweep recipe sharing a single GPU box."""

from __future__ import annotations

import argparse
import json
import shlex
from pathlib import Path

from barge import Box, BoxSpec
from barge.kernel.presets import apply_preset


def build_plan(args: argparse.Namespace) -> tuple[BoxSpec, list[tuple[str, str, str]]]:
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
    script_name = shlex.quote(Path(args.script).name)
    jobs: list[tuple[str, str, str]] = []
    for idx, lr in enumerate(args.lrs.split(","), start=1):
        clean_lr = shlex.quote(lr.strip())
        job_id = f"sweep-{idx}"
        out_remote = shlex.quote(f"/w/sweep/{job_id}.json")
        cmd = f"mkdir -p /w/sweep && python3 {script_name} --lr {clean_lr} --out {out_remote}"
        jobs.append((job_id, cmd, f"sweep/{job_id}.json:{args.out_dir}/{job_id}.json"))
    return spec, jobs


def main() -> int:
    parser = argparse.ArgumentParser(description="Run a multi-job hyperparameter sweep on one box")
    parser.add_argument("--box", default="sweep-box")
    parser.add_argument("--gpu", default="rtx4090,a100")
    parser.add_argument("--lrs", default="1e-4,3e-4,1e-3")
    parser.add_argument("--script", default="train.py")
    parser.add_argument("--out-dir", default="./sweep-results")
    parser.add_argument("--hours", type=float, default=2.0)
    parser.add_argument("--max-usd-hr", type=float, default=0.8)
    parser.add_argument("--budget", type=float, default=1.5)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    spec, planned_jobs = build_plan(args)
    if args.dry_run:
        print(
            json.dumps(
                {
                    "recipe": "sweep",
                    "box": args.box,
                    "spec": spec.to_dict(),
                    "jobs": [
                        {"name": name, "cmd": cmd, "get": get_arg}
                        for name, cmd, get_arg in planned_jobs
                    ],
                },
                indent=2,
            )
        )
        return 0

    with Box(args.box, spec, say=print) as box:
        box.put(args.script, Path(args.script).name)
        submitted = [(box.run(name, cmd), get_arg) for name, cmd, get_arg in planned_jobs]
        results = [job.wait(gets=[get_arg], close=False).to_json() for job, get_arg in submitted]
        print(json.dumps({"results": results}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
