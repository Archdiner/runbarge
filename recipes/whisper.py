"""Batch audio transcription recipe using the whisper preset."""

from __future__ import annotations

import argparse
import json
import shlex
from pathlib import Path

from barge import BoxSpec, run
from barge.kernel.presets import apply_preset, resolve_preset


def build_plan(args: argparse.Namespace) -> tuple[BoxSpec, list[str], str, list[str]]:
    preset = resolve_preset("whisper")
    base = BoxSpec(
        gpu_models=tuple(args.gpu.split(",")),
        gpus=preset.default_gpus,
        cpu=4.0,
        mem=preset.default_mem,
        disk=preset.default_disk,
        hours=args.hours,
        max_usd_hr=args.max_usd_hr,
        budget_usd=args.budget,
    )
    spec = apply_preset(base, "whisper")
    audio_name = Path(args.audio).name
    remote_audio = f"/w/input/{audio_name}"
    puts = [f"{args.audio}:input/{audio_name}"]
    code = (
        "import pathlib\n"
        "from faster_whisper import WhisperModel\n"
        f"model = WhisperModel({json.dumps(args.model)}, device='cuda')\n"
        f"segments, _ = model.transcribe({json.dumps(remote_audio)})\n"
        "text = '\\n'.join(segment.text.strip() for segment in segments)\n"
        "pathlib.Path('/w/transcripts/transcript.txt').write_text(text + '\\n')\n"
    )
    cmd = "mkdir -p /w/transcripts && python3 -c " + shlex.quote(code)
    gets = [f"transcripts:{args.out_dir}"]
    return spec, puts, cmd, gets


def main() -> int:
    parser = argparse.ArgumentParser(description="Transcribe audio with faster-whisper on Akash")
    parser.add_argument("--box", default="whisper-batch")
    parser.add_argument("--gpu", default="rtx4090,rtx3090")
    parser.add_argument("--model", default="large-v3")
    parser.add_argument("--audio", default="sample.wav")
    parser.add_argument("--out-dir", default="./transcripts")
    parser.add_argument("--hours", type=float, default=1.0)
    parser.add_argument("--max-usd-hr", type=float, default=0.6)
    parser.add_argument("--budget", type=float, default=0.6)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    spec, puts, cmd, gets = build_plan(args)
    if args.dry_run:
        print(
            json.dumps(
                {
                    "recipe": "whisper",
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
