from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .outcome import InvalidInput

_SHA256_RE = re.compile(r"[0-9a-fA-F]{64}")

RESERVED_CHECKPOINT_NAMES = ("manifest.json", "latest.json")


def validate_rel_path(raw: str, *, allow_reserved: bool = False) -> str:
    """Validate a safe POSIX relative path inside a checkpoint directory."""
    if not isinstance(raw, str) or not raw:
        raise InvalidInput("checkpoint relative path must be a non-empty string")
    if raw.startswith("/") or "\\" in raw or "\x00" in raw:
        raise InvalidInput(f"checkpoint path {raw!r} must be a relative POSIX path")
    parts = raw.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise InvalidInput(f"checkpoint path {raw!r} may not contain '.', '..', or empty segments")
    if not allow_reserved and raw.casefold() in RESERVED_CHECKPOINT_NAMES:
        raise InvalidInput(
            "checkpoint payload may not use reserved name 'manifest.json' or 'latest.json'"
        )
    return raw


def _require_non_neg_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise InvalidInput(f"{name} must be a non-negative integer, got {value!r}")
    return value


def _require_finite_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise InvalidInput(f"{name} must be a finite number, got {value!r}")
    return float(value)


@dataclass(frozen=True)
class CheckpointFile:
    """Single file entry within a checkpoint manifest."""

    rel_path: str
    size: int
    sha256: str

    def __post_init__(self) -> None:
        validate_rel_path(self.rel_path)
        _require_non_neg_int(self.size, "file size")
        if not isinstance(self.sha256, str) or not _SHA256_RE.fullmatch(self.sha256):
            raise InvalidInput("sha256 must be 64 hex characters")
        object.__setattr__(self, "sha256", self.sha256.lower())


@dataclass(frozen=True)
class CheckpointManifest:
    """Immutable, self-verifying description of a checkpoint snapshot."""

    run_id: str
    epoch: int
    step: int
    created_at: float
    files: tuple[CheckpointFile, ...]
    extra: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.run_id, str) or not self.run_id.strip():
            raise InvalidInput("run_id must be a non-empty string")
        _require_non_neg_int(self.epoch, "epoch")
        _require_non_neg_int(self.step, "step")
        object.__setattr__(self, "created_at", _require_finite_float(self.created_at, "created_at"))
        seen: set[str] = set()
        for entry in self.files:
            if entry.rel_path in seen:
                raise InvalidInput(f"duplicate checkpoint file path {entry.rel_path!r}")
            seen.add(entry.rel_path)

    @property
    def total_bytes(self) -> int:
        return sum(entry.size for entry in self.files)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "epoch": self.epoch,
            "step": self.step,
            "created_at": self.created_at,
            "files": [
                {"rel_path": f.rel_path, "size": f.size, "sha256": f.sha256} for f in self.files
            ],
            "extra": dict(self.extra),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CheckpointManifest:
        if not isinstance(data, Mapping):
            raise InvalidInput("checkpoint manifest must be a mapping")
        for key in ("run_id", "epoch", "step", "created_at", "files"):
            if key not in data:
                raise InvalidInput(f"checkpoint manifest missing required field {key!r}")
        raw_files = data["files"]
        if isinstance(raw_files, (str, bytes)) or not isinstance(raw_files, Sequence):
            raise InvalidInput("checkpoint manifest 'files' must be a sequence")
        files: list[CheckpointFile] = []
        for idx, item in enumerate(raw_files):
            if not isinstance(item, Mapping):
                raise InvalidInput(f"checkpoint manifest files[{idx}] must be a mapping")
            for key in ("rel_path", "size", "sha256"):
                if key not in item:
                    raise InvalidInput(f"checkpoint manifest files[{idx}] missing {key!r}")
            rel_path = item["rel_path"]
            size = item["size"]
            sha256 = item["sha256"]
            if not isinstance(rel_path, str):
                raise InvalidInput(f"checkpoint manifest files[{idx}].rel_path must be a string")
            if not isinstance(sha256, str):
                raise InvalidInput(f"checkpoint manifest files[{idx}].sha256 must be a string")
            files.append(CheckpointFile(rel_path=rel_path, size=size, sha256=sha256))
        raw_extra = data.get("extra")
        if raw_extra is None:
            extra: dict[str, Any] = {}
        elif isinstance(raw_extra, Mapping):
            extra = dict(raw_extra)
        else:
            raise InvalidInput("checkpoint manifest 'extra' must be a mapping")
        return cls(
            run_id=data["run_id"],
            epoch=data["epoch"],
            step=data["step"],
            created_at=data["created_at"],
            files=tuple(files),
            extra=extra,
        )


@dataclass(frozen=True)
class SyncPolicy:
    """Thresholds governing local pull vs external object-store sync."""

    local_max_bytes: int = 500 * 1024 * 1024
    interval_s: float = 300.0

    def __post_init__(self) -> None:
        _require_non_neg_int(self.local_max_bytes, "local_max_bytes")
        interval = _require_finite_float(self.interval_s, "interval_s")
        if interval <= 0:
            raise InvalidInput(f"interval_s must be positive, got {interval!r}")


@dataclass(frozen=True)
class PresignedGrant:
    """Short-lived, epoch-scoped presigned upload grant for a single object."""

    rel_path: str
    put_url: str
    expires_at: float
    epoch: int
    step: int

    def __post_init__(self) -> None:
        validate_rel_path(self.rel_path, allow_reserved=True)
        if not isinstance(self.put_url, str) or not self.put_url.startswith(
            ("http://", "https://")
        ):
            raise InvalidInput("put_url must be an http:// or https:// URL")
        object.__setattr__(self, "expires_at", _require_finite_float(self.expires_at, "expires_at"))
        _require_non_neg_int(self.epoch, "epoch")
        _require_non_neg_int(self.step, "step")


def checkpoint_prefix(run_id: str, epoch: int, step: int) -> str:
    """Build an epoch- and step-scoped object prefix for a run."""
    if not isinstance(run_id, str) or not run_id.strip():
        raise InvalidInput("run_id must be a non-empty string")
    if "/" in run_id or "\\" in run_id or ".." in run_id or "\x00" in run_id:
        raise InvalidInput(f"run_id {run_id!r} contains forbidden path characters")
    _require_non_neg_int(epoch, "epoch")
    _require_non_neg_int(step, "step")
    safe_run = run_id.replace(":", "-")
    return f"runs/{safe_run}/epoch_{epoch}/step_{step}"


def can_accept_manifest(
    current_epoch: int, current_step: int, candidate: CheckpointManifest
) -> bool:
    """Reject manifests from zombie epochs or non-advancing steps within the current epoch."""
    if candidate.epoch < current_epoch:
        return False
    return not (candidate.epoch == current_epoch and candidate.step <= current_step)


def select_latest_manifest(
    manifests: Sequence[CheckpointManifest], min_epoch: int = 0
) -> CheckpointManifest | None:
    """Pick the highest (epoch, step) manifest among those with epoch >= min_epoch."""
    eligible = [m for m in manifests if m.epoch >= min_epoch]
    if not eligible:
        return None
    return max(eligible, key=lambda m: (m.epoch, m.step))


def should_use_local_pull(manifest: CheckpointManifest, policy: SyncPolicy) -> bool:
    """Return True when total checkpoint bytes fit strictly under policy.local_max_bytes."""
    return manifest.total_bytes < policy.local_max_bytes
