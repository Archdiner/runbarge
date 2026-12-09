from __future__ import annotations

import hashlib
import json
import os
import secrets
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..akash.ops import IdempotentOp, retry
from ..akash.transport import Transport, raise_for_status
from ..kernel.budget import ExecutionBudget
from ..kernel.checkpoint import (
    CheckpointManifest,
    PresignedGrant,
    SyncPolicy,
    should_use_local_pull,
)
from ..kernel.failover import fenced_epoch_valid
from ..kernel.ids import RelRemotePath, rel_remote_dir, rel_remote_path
from ..kernel.outcome import CorruptState, DownloadFailed, InvalidInput
from ..kernel.settings import EXPERIMENTAL_ENV, experimental_enabled
from .client import BoxClient
from .staging import contained, local_target, sha256_file, staged_dir

DEFAULT_SYNC_POLICY = SyncPolicy()


def _require_experimental(experimental: bool | None) -> None:
    enabled = experimental if experimental is not None else experimental_enabled(os.environ)
    if not enabled:
        raise InvalidInput(
            f"$BARGE_CKPT sync is experimental; pass --experimental or set {EXPERIMENTAL_ENV}=1"
        )


def _remote_join(base: str, rel: str) -> RelRemotePath:
    root = rel_remote_dir(base)
    return rel_remote_path(f"{root}/{rel}" if root else rel)


def _write_atomic_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{secrets.token_hex(6)}")
    try:
        with tmp.open("wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def _write_atomic_json(path: Path, payload: Mapping[str, Any]) -> None:
    encoded = json.dumps(payload, sort_keys=True, indent=2).encode("utf-8")
    _write_atomic_bytes(path, encoded)


def _read_manifest_file(path: Path) -> CheckpointManifest | None:
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return CheckpointManifest.from_dict(raw)
    except (OSError, ValueError, InvalidInput) as exc:
        raise CorruptState(f"corrupt checkpoint manifest at {path}: {exc}") from None


def _check_run_id(
    manifest: CheckpointManifest,
    existing: CheckpointManifest | None,
    expected_run_id: str | None,
) -> None:
    if expected_run_id is not None and manifest.run_id != expected_run_id:
        raise InvalidInput(
            f"refusing checkpoint from run_id={manifest.run_id!r}; "
            f"expected run_id={expected_run_id!r}"
        )
    if existing is not None and existing.run_id != manifest.run_id:
        raise InvalidInput(
            f"refusing checkpoint from run_id={manifest.run_id!r}; "
            f"stored run_id={existing.run_id!r}"
        )


def pull_checkpoint_local(
    client: BoxClient,
    remote_ckpt_dir: str,
    local_store_dir: Path,
    active_epoch: int,
    budget: ExecutionBudget,
    policy: SyncPolicy = DEFAULT_SYNC_POLICY,
    expected_run_id: str | None = None,
    *,
    experimental: bool | None = None,
) -> CheckpointManifest | None:
    """Pull a verified checkpoint from a box agent into an epoch-fenced local store."""
    _require_experimental(experimental)
    manifest_remote = _remote_join(remote_ckpt_dir, "manifest.json")
    stat = client.stat(manifest_remote, budget)
    if stat is None or stat.get("isdir"):
        return None

    with tempfile.TemporaryDirectory(prefix="barge-ckpt-manifest-") as tmp_dir:
        tmp_manifest = Path(tmp_dir) / "manifest.json"
        client.get_file(manifest_remote, int(stat["size"]), local_target(str(tmp_manifest)), budget)
        try:
            raw = json.loads(tmp_manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise DownloadFailed(f"remote manifest.json is invalid JSON: {exc}") from None
        manifest = CheckpointManifest.from_dict(raw)

    if not fenced_epoch_valid(active_epoch, manifest.epoch):
        raise InvalidInput(
            f"refusing checkpoint from epoch={manifest.epoch}; active epoch is {active_epoch}"
        )
    existing = _read_manifest_file(local_store_dir / "latest.json")
    _check_run_id(manifest, existing, expected_run_id)
    if existing is not None:
        if existing.epoch > manifest.epoch:
            raise InvalidInput(
                f"refusing stale checkpoint epoch={manifest.epoch}; stored epoch={existing.epoch}"
            )
        if existing.epoch == manifest.epoch and existing.step >= manifest.step:
            return None

    if not should_use_local_pull(manifest, policy):
        return None

    dest_dir = local_store_dir / f"epoch_{manifest.epoch}" / f"step_{manifest.step}"
    dest_dir.parent.mkdir(parents=True, exist_ok=True)
    with staged_dir(dest_dir, secrets.token_hex(6)) as stage:
        for entry in manifest.files:
            remote_file = _remote_join(remote_ckpt_dir, entry.rel_path)
            target = contained(stage, entry.rel_path)
            client.get_file(remote_file, entry.size, target, budget)
            if target.path.stat().st_size != entry.size:
                raise DownloadFailed(f"size mismatch for {entry.rel_path}")
            got_sha = sha256_file(target.path)
            if got_sha != entry.sha256:
                raise DownloadFailed(
                    f"checksum mismatch for {entry.rel_path}: "
                    f"manifest={entry.sha256}, got={got_sha}"
                )
        _write_atomic_json(stage / "manifest.json", manifest.to_dict())

    _write_atomic_json(local_store_dir / "latest.json", manifest.to_dict())
    return manifest


def restore_checkpoint_local(
    client: BoxClient,
    local_store_dir: Path,
    remote_ckpt_dir: str,
    budget: ExecutionBudget,
    *,
    experimental: bool | None = None,
) -> CheckpointManifest | None:
    """Restore the latest verified local checkpoint to a remote box, manifest last."""
    _require_experimental(experimental)
    manifest = _read_manifest_file(local_store_dir / "latest.json")
    if manifest is None:
        return None

    step_dir = local_store_dir / f"epoch_{manifest.epoch}" / f"step_{manifest.step}"
    verified_paths: list[tuple[Path, RelRemotePath]] = []
    for entry in manifest.files:
        local_path = contained(step_dir, entry.rel_path).path
        if not local_path.is_file():
            raise CorruptState(f"missing local checkpoint file {local_path}")
        if local_path.stat().st_size != entry.size:
            raise CorruptState(f"size mismatch for local checkpoint file {local_path}")
        if sha256_file(local_path) != entry.sha256:
            raise CorruptState(f"checksum mismatch for local checkpoint file {local_path}")
        verified_paths.append((local_path, _remote_join(remote_ckpt_dir, entry.rel_path)))

    for local_path, remote_path in verified_paths:
        client.put(local_path, remote_path, budget)

    with tempfile.TemporaryDirectory(prefix="barge-ckpt-restore-") as tmp_dir:
        tmp_manifest = Path(tmp_dir) / "manifest.json"
        _write_atomic_json(tmp_manifest, manifest.to_dict())
        client.put(tmp_manifest, _remote_join(remote_ckpt_dir, "manifest.json"), budget)

    return manifest


def _validate_grant(
    grant: PresignedGrant,
    manifest: CheckpointManifest,
    now: float,
    expected_rel_path: str,
    active_epoch: int,
    expected_run_id: str | None,
    label: str,
) -> None:
    if grant.step != manifest.step:
        raise InvalidInput(
            f"refusing mismatched step presigned grant for {label}: "
            f"grant.step={grant.step}, manifest.step={manifest.step}"
        )
    if grant.rel_path != expected_rel_path:
        raise InvalidInput(
            f"refusing mismatched rel_path presigned grant for {label}: "
            f"grant.rel_path={grant.rel_path}, expected={expected_rel_path}"
        )
    if grant.epoch != active_epoch:
        raise InvalidInput(
            f"refusing cross-epoch presigned grant for {label}: "
            f"grant.epoch={grant.epoch}, active_epoch={active_epoch}"
        )
    if grant.epoch != manifest.epoch:
        raise InvalidInput(
            f"refusing cross-epoch presigned grant for {label}: "
            f"grant.epoch={grant.epoch}, manifest.epoch={manifest.epoch}"
        )
    if expected_run_id is not None and manifest.run_id != expected_run_id:
        raise InvalidInput(
            f"refusing foreign run_id presigned grant for {label}: "
            f"manifest.run_id={manifest.run_id}, expected={expected_run_id}"
        )
    if grant.expires_at <= now:
        raise InvalidInput(
            f"refusing expired presigned grant for {label}: "
            f"expires_at={grant.expires_at} <= now={now}"
        )


def push_checkpoint_presigned(
    transport: Transport,
    local_dir: Path,
    manifest: CheckpointManifest,
    grants: Mapping[str, PresignedGrant],
    manifest_grant: PresignedGrant,
    now: float,
    budget: ExecutionBudget,
    *,
    active_epoch: int | None = None,
    expected_run_id: str | None = None,
    experimental: bool | None = None,
) -> int:
    """Upload checkpoint files then manifest.json last using epoch-scoped presigned PUT URLs."""
    _require_experimental(experimental)
    ref_epoch = manifest.epoch if active_epoch is None else active_epoch
    _validate_grant(
        manifest_grant, manifest, now, "manifest.json", ref_epoch, expected_run_id, "manifest.json"
    )

    uploads: list[tuple[Path, str, str]] = []
    for entry in manifest.files:
        grant = grants.get(entry.rel_path)
        if grant is None:
            raise InvalidInput(f"missing presigned grant for {entry.rel_path}")
        _validate_grant(
            grant, manifest, now, entry.rel_path, ref_epoch, expected_run_id, entry.rel_path
        )
        local_path = contained(local_dir, entry.rel_path).path
        if not local_path.is_file():
            raise InvalidInput(f"checkpoint file {local_path} does not exist")
        if local_path.stat().st_size != entry.size:
            raise InvalidInput(f"size mismatch for {entry.rel_path} before upload")
        if sha256_file(local_path) != entry.sha256:
            raise InvalidInput(f"sha256 mismatch for {entry.rel_path} before upload")
        uploads.append((local_path, grant.put_url, entry.sha256))

    for local_path, put_url, sha in uploads:
        payload = local_path.read_bytes()

        def put_file(
            timeout: float, url: str = put_url, body: bytes = payload, digest: str = sha
        ) -> None:
            resp = transport.send(
                "PUT",
                url,
                timeout=timeout,
                headers={
                    "x-amz-content-sha256": digest,
                    "content-type": "application/octet-stream",
                },
                data=body,
            )
            raise_for_status(resp, f"presigned put {url}")

        retry(IdempotentOp(f"put {local_path.name}", put_file), budget)

    if budget.now() >= manifest_grant.expires_at:
        raise InvalidInput(
            f"manifest presigned grant expired before upload: "
            f"expires_at={manifest_grant.expires_at} <= now={budget.now()}"
        )

    manifest_bytes = json.dumps(manifest.to_dict(), sort_keys=True, indent=2).encode("utf-8")
    manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()

    def put_manifest(timeout: float) -> None:
        resp = transport.send(
            "PUT",
            manifest_grant.put_url,
            timeout=timeout,
            headers={
                "x-amz-content-sha256": manifest_sha,
                "content-type": "application/json",
            },
            data=manifest_bytes,
        )
        raise_for_status(resp, "presigned put manifest.json")

    retry(IdempotentOp("put manifest.json", put_manifest), budget)
    return manifest.total_bytes


def pull_checkpoint_presigned(
    transport: Transport,
    manifest_url: str,
    file_urls: Mapping[str, str],
    dest_dir: Path,
    active_epoch: int,
    budget: ExecutionBudget,
    expected_run_id: str | None = None,
    *,
    experimental: bool | None = None,
) -> CheckpointManifest:
    """Download manifest and files via presigned GET URLs and swap atomically."""
    _require_experimental(experimental)

    def fetch_manifest(timeout: float) -> bytes:
        resp = transport.send("GET", manifest_url, timeout=timeout)
        return raise_for_status(resp, "fetch presigned manifest").body

    manifest_raw = retry(IdempotentOp("get manifest.json", fetch_manifest), budget)
    try:
        parsed = json.loads(manifest_raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise DownloadFailed(f"presigned manifest.json is invalid JSON: {exc}") from None
    manifest = CheckpointManifest.from_dict(parsed)

    if not fenced_epoch_valid(active_epoch, manifest.epoch):
        raise InvalidInput(
            f"refusing checkpoint from epoch={manifest.epoch}; active epoch is {active_epoch}"
        )
    existing = _read_manifest_file(dest_dir / "manifest.json") or _read_manifest_file(
        dest_dir / "latest.json"
    )
    _check_run_id(manifest, existing, expected_run_id)
    if existing is not None and existing.epoch > manifest.epoch:
        raise InvalidInput(
            f"refusing stale checkpoint epoch={manifest.epoch}; stored epoch={existing.epoch}"
        )
    if existing is not None and existing.epoch == manifest.epoch and manifest.step <= existing.step:
        raise InvalidInput(
            f"refusing stale checkpoint epoch={manifest.epoch} step={manifest.step}; "
            f"stored step={existing.step}"
        )

    for entry in manifest.files:
        if entry.rel_path not in file_urls:
            raise InvalidInput(f"missing presigned GET URL for {entry.rel_path}")

    dest_dir.parent.mkdir(parents=True, exist_ok=True)
    with staged_dir(dest_dir, secrets.token_hex(6)) as stage:
        for entry in manifest.files:
            url = file_urls[entry.rel_path]

            def fetch_file(timeout: float, target_url: str = url) -> bytes:
                resp = transport.send("GET", target_url, timeout=timeout)
                return raise_for_status(resp, f"fetch presigned {target_url}").body

            data = retry(IdempotentOp(f"get {entry.rel_path}", fetch_file), budget)
            if len(data) != entry.size:
                raise DownloadFailed(
                    f"size mismatch for {entry.rel_path}: expected {entry.size}, got {len(data)}"
                )
            got_sha = hashlib.sha256(data).hexdigest()
            if got_sha != entry.sha256:
                raise DownloadFailed(
                    f"checksum mismatch for {entry.rel_path}: "
                    f"expected {entry.sha256}, got {got_sha}"
                )
            target = contained(stage, entry.rel_path)
            target.path.parent.mkdir(parents=True, exist_ok=True)
            with target.path.open("wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
        _write_atomic_json(stage / "manifest.json", manifest.to_dict())

    return manifest
