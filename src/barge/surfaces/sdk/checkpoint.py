from __future__ import annotations

import hashlib
import json
import os
import secrets
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from ...kernel.checkpoint import CheckpointFile, CheckpointManifest, validate_rel_path
from ...kernel.outcome import InvalidInput

CKPT_ENV = "BARGE_CKPT"
EPOCH_ENV = "BARGE_EPOCH"
RUN_ENV = "BARGE_RUN_ID"

_CHUNK_BYTES = 1 << 20


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(_CHUNK_BYTES), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _resolve_ckpt_dir(ckpt_dir: str | Path | None) -> Path:
    raw = str(ckpt_dir) if ckpt_dir is not None else os.environ.get(CKPT_ENV, "")
    if not raw.strip():
        raise InvalidInput(f"{CKPT_ENV} is not set and ckpt_dir was not provided")
    return Path(raw).expanduser()


def _resolve_epoch(epoch: int | None) -> int:
    if epoch is not None:
        if isinstance(epoch, bool) or not isinstance(epoch, int) or epoch < 0:
            raise InvalidInput(f"epoch must be a non-negative integer, got {epoch!r}")
        return epoch
    raw = os.environ.get(EPOCH_ENV, "").strip()
    if not raw:
        return 0
    try:
        parsed = int(raw)
    except ValueError as exc:
        raise InvalidInput(f"{EPOCH_ENV} must be an integer, got {raw!r}") from exc
    if parsed < 0:
        raise InvalidInput(f"{EPOCH_ENV} must be non-negative, got {parsed}")
    return parsed


def _resolve_run_id(run_id: str | None) -> str:
    if run_id is not None:
        if not isinstance(run_id, str) or not run_id.strip():
            raise InvalidInput("run_id must be a non-empty string")
        return run_id
    env_run = os.environ.get(RUN_ENV, "").strip()
    return env_run or "local"


def _contained_dest(base: Path, rel_path: str) -> Path:
    clean = validate_rel_path(rel_path)
    base_resolved = base.resolve()
    candidate = base_resolved.joinpath(*clean.split("/"))
    # Resolve unconditionally: resolve() follows existing symlink ancestors even
    # when the leaf subdirectories do not exist yet.
    resolved = candidate.resolve()
    if not resolved.is_relative_to(base_resolved):
        raise InvalidInput(f"{rel_path!r} escapes checkpoint directory {base}")
    if candidate.is_symlink():
        raise InvalidInput(f"{candidate} is a symlink; refusing to write through it")
    return candidate


def _copy_atomic_and_hash(src: Path, dest: Path) -> tuple[int, str]:
    if not src.is_file():
        raise InvalidInput(f"checkpoint source {src} is not a file")
    src_resolved = src.resolve()
    dest_resolved = dest.resolve()
    if src_resolved == dest_resolved:
        return dest.stat().st_size, _sha256_file(dest)

    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.tmp-{secrets.token_hex(6)}")
    digest = hashlib.sha256()
    size = 0
    try:
        with src.open("rb") as in_fh, tmp.open("wb") as out_fh:
            for chunk in iter(lambda: in_fh.read(_CHUNK_BYTES), b""):
                out_fh.write(chunk)
                digest.update(chunk)
                size += len(chunk)
            out_fh.flush()
            os.fsync(out_fh.fileno())
        os.replace(tmp, dest)
    finally:
        if tmp.exists():
            tmp.unlink()
    return size, digest.hexdigest()


def _write_manifest_atomic(base: Path, manifest: CheckpointManifest) -> None:
    target = base / "manifest.json"
    tmp = base / f".manifest.json.tmp-{secrets.token_hex(6)}"
    payload = json.dumps(manifest.to_dict(), sort_keys=True, indent=2).encode("utf-8")
    try:
        with tmp.open("wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink()


def checkpoint(
    step: int,
    files: Mapping[str, str | Path] | Sequence[str | Path],
    *,
    ckpt_dir: str | Path | None = None,
    epoch: int | None = None,
    run_id: str | None = None,
    extra: Mapping[str, Any] | None = None,
) -> CheckpointManifest:
    """Stage checkpoint files into ckpt_dir and atomically commit manifest.json."""
    if isinstance(step, bool) or not isinstance(step, int) or step < 0:
        raise InvalidInput(f"step must be a non-negative integer, got {step!r}")
    if isinstance(files, (str, bytes, Path)):
        raise InvalidInput("files must be a mapping or sequence of paths")

    base = _resolve_ckpt_dir(ckpt_dir)
    base.mkdir(parents=True, exist_ok=True)
    base_resolved = base.resolve()
    resolved_epoch = _resolve_epoch(epoch)
    resolved_run = _resolve_run_id(run_id)

    pairs: list[tuple[str, Path]] = []
    if isinstance(files, Mapping):
        for rel, src in files.items():
            pairs.append((str(rel), Path(src).expanduser()))
    else:
        for src in files:
            src_path = Path(src).expanduser()
            src_resolved = src_path.resolve()
            if src_resolved.is_relative_to(base_resolved):
                rel = src_resolved.relative_to(base_resolved).as_posix()
            else:
                rel = src_path.name
            pairs.append((rel, src_path))

    ckpt_files: list[CheckpointFile] = []
    for rel, src_path in pairs:
        dest = _contained_dest(base, rel)
        size, sha256 = _copy_atomic_and_hash(src_path, dest)
        ckpt_files.append(CheckpointFile(rel_path=rel, size=size, sha256=sha256))

    manifest = CheckpointManifest(
        run_id=resolved_run,
        epoch=resolved_epoch,
        step=step,
        created_at=time.time(),
        files=tuple(ckpt_files),
        extra=dict(extra or {}),
    )
    _write_manifest_atomic(base, manifest)
    return manifest


def latest_checkpoint(ckpt_dir: str | Path | None = None) -> CheckpointManifest | None:
    """Read and verify manifest.json and every referenced file's SHA-256."""
    raw_dir = str(ckpt_dir) if ckpt_dir is not None else os.environ.get(CKPT_ENV, "")
    if not raw_dir.strip():
        return None
    base = Path(raw_dir).expanduser()
    manifest_path = base / "manifest.json"
    if not manifest_path.is_file() or manifest_path.is_symlink():
        return None
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest = CheckpointManifest.from_dict(data)
    except (OSError, ValueError, InvalidInput):
        return None

    base_resolved = base.resolve()
    for entry in manifest.files:
        candidate = base_resolved.joinpath(*entry.rel_path.split("/"))
        if candidate.is_symlink() or not candidate.is_file():
            return None
        resolved = candidate.resolve()
        if not resolved.is_relative_to(base_resolved):
            return None
        try:
            if candidate.stat().st_size != entry.size:
                return None
            if _sha256_file(candidate) != entry.sha256:
                return None
        except OSError:
            return None

    return manifest
