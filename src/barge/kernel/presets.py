from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from .outcome import InvalidInput
from .spec import DEFAULT_IMAGE, BoxSpec


@dataclass(frozen=True)
class ImagePreset:
    """Curated slim container preset with default resource sizing."""

    name: str
    image: str
    default_gpus: int
    default_mem: str
    default_disk: str
    setup: str = ""
    notes: str = ""


IMAGE_PRESETS: Mapping[str, ImagePreset] = {
    "vllm": ImagePreset(
        name="vllm",
        image="vllm/vllm-openai:v0.6.4.post1",
        default_gpus=1,
        default_mem="48Gi",
        default_disk="60Gi",
        notes="OpenAI-compatible LLM serving on localhost:8081",
    ),
    "pytorch": ImagePreset(
        name="pytorch",
        image="pytorch/pytorch:2.5.1-cuda12.4-cudnn9-runtime",
        default_gpus=1,
        default_mem="32Gi",
        default_disk="50Gi",
        notes="Slim CUDA PyTorch runtime for training and evals",
    ),
    "pytorch-devel": ImagePreset(
        name="pytorch-devel",
        image="pytorch/pytorch:2.5.1-cuda12.4-cudnn9-devel",
        default_gpus=1,
        default_mem="32Gi",
        default_disk="60Gi",
        notes="CUDA PyTorch with gcc and nvcc for Triton, torch.compile, and C extensions",
    ),
    "whisper": ImagePreset(
        name="whisper",
        image="python:3.12-slim",
        default_gpus=1,
        default_mem="16Gi",
        default_disk="30Gi",
        setup="pip install -q faster-whisper",
        notes="Audio transcription with faster-whisper",
    ),
}


def resolve_preset(name: str) -> ImagePreset:
    """Look up a preset by case-insensitive name."""
    key = name.strip().lower()
    preset = IMAGE_PRESETS.get(key)
    if preset is None:
        valid = ", ".join(sorted(IMAGE_PRESETS))
        raise InvalidInput(f"unknown preset {name!r}; valid presets: {valid}")
    return preset


def apply_preset(spec: BoxSpec, preset_name: str) -> BoxSpec:
    """Return an updated BoxSpec applying preset image and setup when not overridden."""
    preset = resolve_preset(preset_name)
    image = preset.image if spec.image == DEFAULT_IMAGE else spec.image
    setup = spec.setup or preset.setup
    return replace(spec, image=image, setup=setup)


def status_risk_metrics(
    active_epoch: int,
    spent_usd: float,
    now: float,
    last_checkpoint_at: float | None,
    sync_interval_s: float,
) -> dict[str, Any]:
    """Compute live spend, checkpoint age, and bounded work-at-risk metrics."""
    interval = max(0.0, float(sync_interval_s))
    if last_checkpoint_at is None:
        age: float | None = None
        at_risk = interval
    else:
        age = round(max(0.0, float(now) - float(last_checkpoint_at)), 3)
        at_risk = min(age, interval)
    return {
        "active_epoch": int(active_epoch),
        "live_spend_usd": round(max(0.0, float(spent_usd)), 6),
        "last_checkpoint_age_s": age,
        "max_work_at_risk_s": round(at_risk, 3),
    }
