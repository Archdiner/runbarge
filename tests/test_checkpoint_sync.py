from __future__ import annotations

import hashlib
import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from fakes import Box

from barge.akash.clock import SystemClock
from barge.akash.transport import RequestsTransport
from barge.kernel.budget import ExecutionBudget
from barge.kernel.checkpoint import (
    CheckpointFile,
    CheckpointManifest,
    PresignedGrant,
    SyncPolicy,
    can_accept_manifest,
    checkpoint_prefix,
    select_latest_manifest,
    should_use_local_pull,
)
from barge.kernel.outcome import DownloadFailed, InvalidInput
from barge.remote.client import BoxClient
from barge.remote.sync import (
    pull_checkpoint_local,
    pull_checkpoint_presigned,
    push_checkpoint_presigned,
    restore_checkpoint_local,
)
from barge.surfaces.sdk.checkpoint import (
    CKPT_ENV,
    EPOCH_ENV,
    RUN_ENV,
    checkpoint,
    latest_checkpoint,
)


@pytest.fixture(autouse=True)
def _enable_experimental(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BARGE_EXPERIMENTAL", "1")


REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_lint_module() -> Any:
    spec = importlib.util.spec_from_file_location("barge_lint", REPO_ROOT / "scripts" / "lint.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _budget(seconds: float = 30.0) -> ExecutionBudget:
    clock = SystemClock()
    return ExecutionBudget(deadline=clock.now() + seconds, clock=clock)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _FakeS3:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.put_log: list[tuple[str, str | None]] = []
        self.corrupt_key: str | None = None
        self.lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_PUT(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                key = self.path.lstrip("/")
                digest = self.headers.get("x-amz-content-sha256")
                with fake.lock:
                    fake.objects[key] = body
                    fake.put_log.append((key, digest))
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_GET(self) -> None:
                key = self.path.lstrip("/")
                with fake.lock:
                    data = fake.objects.get(key)
                    corrupt = fake.corrupt_key == key
                if data is None:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if corrupt and data:
                    data = bytes([data[0] ^ 0xFF]) + data[1:]
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def url(self, key: str) -> str:
        return f"{self.base_url}/{key.lstrip('/')}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def test_kernel_manifest_validation_and_helpers() -> None:
    sha_a = _sha(b"weights")
    manifest = CheckpointManifest(
        run_id="abcd1234abcd1234:ef012345ef012345",
        epoch=1,
        step=250,
        created_at=1_800_000_000.0,
        files=(CheckpointFile("weights/model.pt", 7, sha_a),),
        extra={"loss": 0.125},
    )
    roundtrip = CheckpointManifest.from_dict(manifest.to_dict())
    assert roundtrip == manifest
    assert roundtrip.total_bytes == 7
    assert (
        checkpoint_prefix(manifest.run_id, manifest.epoch, manifest.step)
        == "runs/abcd1234abcd1234-ef012345ef012345/epoch_1/step_250"
    )

    assert can_accept_manifest(1, -1, manifest) is True
    assert can_accept_manifest(1, 200, manifest) is True
    assert can_accept_manifest(1, 250, manifest) is False
    assert can_accept_manifest(1, 300, manifest) is False
    assert can_accept_manifest(2, 0, manifest) is False

    m_e0 = CheckpointManifest("run-1", 0, 999, 100.0, ())
    m_e1_s10 = CheckpointManifest("run-1", 1, 10, 101.0, ())
    m_e1_s20 = CheckpointManifest("run-1", 1, 20, 102.0, ())
    assert select_latest_manifest([m_e0, m_e1_s10, m_e1_s20], min_epoch=0) == m_e1_s20
    assert select_latest_manifest([m_e0], min_epoch=1) is None

    assert should_use_local_pull(manifest, SyncPolicy(local_max_bytes=8)) is True
    assert should_use_local_pull(manifest, SyncPolicy(local_max_bytes=7)) is False

    for bad_path in ("/abs/path", "../escape", "a/../b", "a//b", ""):
        with pytest.raises(InvalidInput):
            CheckpointFile(bad_path, 1, sha_a)
    with pytest.raises(InvalidInput):
        CheckpointFile("ok.pt", -1, sha_a)
    with pytest.raises(InvalidInput):
        CheckpointFile("ok.pt", 1, "not-a-sha")
    with pytest.raises(InvalidInput):
        CheckpointManifest.from_dict({**manifest.to_dict(), "epoch": -1})
    with pytest.raises(InvalidInput):
        CheckpointManifest.from_dict({**manifest.to_dict(), "step": -1})


def test_sdk_checkpoint_atomic_roundtrip_and_corruption_detection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ckpt_dir = tmp_path / "ckpt"
    src_dir = tmp_path / "train"
    src_dir.mkdir()
    model_src = src_dir / "model.pt"
    opt_src = src_dir / "optim.pt"
    model_bytes = b"pytorch-model-weights-v1"
    opt_bytes = b"adamw-state-v1"
    model_src.write_bytes(model_bytes)
    opt_src.write_bytes(opt_bytes)

    monkeypatch.setenv(CKPT_ENV, str(ckpt_dir))
    monkeypatch.setenv(EPOCH_ENV, "2")
    monkeypatch.setenv(RUN_ENV, "inst1234:tok5678")

    assert latest_checkpoint() is None

    manifest = checkpoint(
        100,
        {"weights/model.pt": model_src, "optim.pt": opt_src},
        extra={"loss": 0.42},
    )
    assert manifest.epoch == 2
    assert manifest.step == 100
    assert manifest.run_id == "inst1234:tok5678"
    assert (ckpt_dir / "manifest.json").is_file()
    assert not list(ckpt_dir.glob(".manifest.json.tmp-*"))

    verified = latest_checkpoint()
    assert verified is not None
    assert verified.step == 100
    assert verified.epoch == 2
    assert verified.extra["loss"] == 0.42
    assert (ckpt_dir / "weights" / "model.pt").read_bytes() == model_bytes

    seq_file = ckpt_dir / "metrics.json"
    seq_file.write_text('{"acc": 0.99}', encoding="utf-8")
    manifest2 = checkpoint(101, [ckpt_dir / "weights" / "model.pt", seq_file])
    assert manifest2.step == 101
    assert latest_checkpoint() is not None

    (ckpt_dir / "weights" / "model.pt").write_bytes(b"corrupted-weights-bytes!")
    assert latest_checkpoint() is None

    manifest3 = checkpoint(102, {"optim.pt": opt_src})
    assert manifest3.step == 102
    (ckpt_dir / "optim.pt").unlink()
    assert latest_checkpoint() is None


def test_local_pull_and_restore_against_real_agent(tmp_path: Path) -> None:
    box = Box(tmp_path / "box1_w", tmp_path / "box1_rt", "tok", "inst:run")
    box.start(fresh_boot=True)
    box2 = Box(tmp_path / "box2_w", tmp_path / "box2_rt", "tok", "inst:run2")
    box2.start(fresh_boot=True)
    try:
        client1 = BoxClient(RequestsTransport(), box.url, "tok")
        client2 = BoxClient(RequestsTransport(), box2.url, "tok")
        local_store = tmp_path / "local_store"

        assert pull_checkpoint_local(client1, "ckpt", local_store, 0, _budget()) is None

        remote_ckpt = box.root / "ckpt"
        remote_ckpt.mkdir(parents=True, exist_ok=True)
        w1 = remote_ckpt / "sub" / "model.pt"
        w1.parent.mkdir(parents=True, exist_ok=True)
        w1.write_bytes(b"checkpoint-epoch0-step50")
        checkpoint(50, [w1], ckpt_dir=remote_ckpt, epoch=0, run_id="inst:run")

        pulled = pull_checkpoint_local(client1, "ckpt", local_store, 0, _budget())
        assert pulled is not None
        assert pulled.epoch == 0
        assert pulled.step == 50
        step_dir = local_store / "epoch_0" / "step_50"
        assert (step_dir / "sub" / "model.pt").read_bytes() == b"checkpoint-epoch0-step50"
        assert (local_store / "latest.json").is_file()

        assert pull_checkpoint_local(client1, "ckpt", local_store, 0, _budget()) is None

        too_small = SyncPolicy(local_max_bytes=4)
        w1.write_bytes(b"checkpoint-epoch0-step60-larger")
        checkpoint(60, [w1], ckpt_dir=remote_ckpt, epoch=0, run_id="inst:run")
        assert pull_checkpoint_local(client1, "ckpt", local_store, 0, _budget(), too_small) is None

        pulled60 = pull_checkpoint_local(client1, "ckpt", local_store, 0, _budget())
        assert pulled60 is not None
        assert pulled60.step == 60

        restored = restore_checkpoint_local(client2, local_store, "ckpt", _budget())
        assert restored is not None
        assert restored.step == 60
        verified_on_box2 = latest_checkpoint(box2.root / "ckpt")
        assert verified_on_box2 is not None
        assert verified_on_box2.step == 60
        assert (
            box2.root / "ckpt" / "sub" / "model.pt"
        ).read_bytes() == b"checkpoint-epoch0-step60-larger"
    finally:
        box.stop()
        box.kill_jobs()
        box2.stop()
        box2.kill_jobs()


def test_split_brain_zombie_epoch_fencing(tmp_path: Path) -> None:
    zombie_box = Box(tmp_path / "zombie_w", tmp_path / "zombie_rt", "tok", "inst:run")
    healthy_box = Box(tmp_path / "healthy_w", tmp_path / "healthy_rt", "tok", "inst:run")
    zombie_box.start(fresh_boot=True)
    healthy_box.start(fresh_boot=True)
    try:
        zombie_client = BoxClient(RequestsTransport(), zombie_box.url, "tok")
        healthy_client = BoxClient(RequestsTransport(), healthy_box.url, "tok")
        local_store = tmp_path / "store"

        z_ckpt = zombie_box.root / "ckpt"
        z_ckpt.mkdir(parents=True, exist_ok=True)
        (z_ckpt / "model.pt").write_bytes(b"zombie-epoch-0-data")
        checkpoint(500, [z_ckpt / "model.pt"], ckpt_dir=z_ckpt, epoch=0, run_id="inst:run")

        with pytest.raises(InvalidInput):
            pull_checkpoint_local(zombie_client, "ckpt", local_store, 1, _budget())
        assert not (local_store / "latest.json").exists()

        h_ckpt = healthy_box.root / "ckpt"
        h_ckpt.mkdir(parents=True, exist_ok=True)
        (h_ckpt / "model.pt").write_bytes(b"healthy-epoch-1-data")
        checkpoint(10, [h_ckpt / "model.pt"], ckpt_dir=h_ckpt, epoch=1, run_id="inst:run")

        accepted = pull_checkpoint_local(healthy_client, "ckpt", local_store, 1, _budget())
        assert accepted is not None
        assert accepted.epoch == 1
        assert accepted.step == 10

        with pytest.raises(InvalidInput):
            pull_checkpoint_local(zombie_client, "ckpt", local_store, 0, _budget())

        latest_raw = json.loads((local_store / "latest.json").read_text(encoding="utf-8"))
        latest_manifest = CheckpointManifest.from_dict(latest_raw)
        assert latest_manifest.epoch == 1
        assert latest_manifest.step == 10
    finally:
        zombie_box.stop()
        zombie_box.kill_jobs()
        healthy_box.stop()
        healthy_box.kill_jobs()


def test_presigned_push_and_pull_against_fake_s3(tmp_path: Path) -> None:
    s3 = _FakeS3()
    try:
        ckpt_dir = tmp_path / "ckpt"
        ckpt_dir.mkdir()
        model_data = b"large-checkpoint-shard-bytes"
        config_data = b'{"hidden_size": 4096}'
        (ckpt_dir / "shards").mkdir()
        (ckpt_dir / "shards" / "part0.bin").write_bytes(model_data)
        (ckpt_dir / "config.json").write_bytes(config_data)

        manifest = checkpoint(
            42,
            {
                "shards/part0.bin": ckpt_dir / "shards" / "part0.bin",
                "config.json": ckpt_dir / "config.json",
            },
            ckpt_dir=ckpt_dir,
            epoch=1,
            run_id="abcd1234abcd1234:ef012345ef012345",
        )
        prefix = checkpoint_prefix(manifest.run_id, manifest.epoch, manifest.step)
        assert prefix == "runs/abcd1234abcd1234-ef012345ef012345/epoch_1/step_42"

        now = 1_800_000_000.0
        grants = {
            f.rel_path: PresignedGrant(
                rel_path=f.rel_path,
                put_url=s3.url(f"{prefix}/{f.rel_path}"),
                expires_at=now + 300.0,
                epoch=1,
                step=42,
            )
            for f in manifest.files
        }
        manifest_grant = PresignedGrant(
            rel_path="manifest.json",
            put_url=s3.url(f"{prefix}/manifest.json"),
            expires_at=now + 300.0,
            epoch=1,
            step=42,
        )

        expired_manifest_grant = PresignedGrant(
            rel_path="manifest.json",
            put_url=s3.url(f"{prefix}/manifest.json"),
            expires_at=now - 1.0,
            epoch=1,
            step=42,
        )
        with pytest.raises(InvalidInput):
            push_checkpoint_presigned(
                RequestsTransport(),
                ckpt_dir,
                manifest,
                grants,
                expired_manifest_grant,
                now,
                _budget(),
            )
        assert s3.put_log == []

        cross_epoch_grants = dict(grants)
        cross_epoch_grants["config.json"] = PresignedGrant(
            rel_path="config.json",
            put_url=s3.url(f"{prefix}/config.json"),
            expires_at=now + 300.0,
            epoch=0,
            step=42,
        )
        with pytest.raises(InvalidInput):
            push_checkpoint_presigned(
                RequestsTransport(),
                ckpt_dir,
                manifest,
                cross_epoch_grants,
                manifest_grant,
                now,
                _budget(),
            )
        assert s3.put_log == []

        uploaded_bytes = push_checkpoint_presigned(
            RequestsTransport(),
            ckpt_dir,
            manifest,
            grants,
            manifest_grant,
            now,
            _budget(),
        )
        assert uploaded_bytes == len(model_data) + len(config_data)
        assert len(s3.put_log) == 3
        assert s3.put_log[-1][0] == f"{prefix}/manifest.json"
        uploaded_keys = [entry[0] for entry in s3.put_log]
        assert uploaded_keys[:-1] == [
            f"{prefix}/shards/part0.bin",
            f"{prefix}/config.json",
        ]
        assert s3.put_log[0][1] == _sha(model_data)
        assert s3.put_log[1][1] == _sha(config_data)

        dest_dir = tmp_path / "pulled"
        file_urls = {f.rel_path: s3.url(f"{prefix}/{f.rel_path}") for f in manifest.files}
        manifest_url = s3.url(f"{prefix}/manifest.json")

        with pytest.raises(InvalidInput):
            pull_checkpoint_presigned(
                RequestsTransport(),
                manifest_url,
                file_urls,
                dest_dir,
                active_epoch=2,
                budget=_budget(),
            )
        assert not dest_dir.exists()

        s3.corrupt_key = f"{prefix}/shards/part0.bin"
        with pytest.raises(DownloadFailed):
            pull_checkpoint_presigned(
                RequestsTransport(),
                manifest_url,
                file_urls,
                dest_dir,
                active_epoch=1,
                budget=_budget(),
            )
        assert not dest_dir.exists()

        s3.corrupt_key = None
        pulled = pull_checkpoint_presigned(
            RequestsTransport(),
            manifest_url,
            file_urls,
            dest_dir,
            active_epoch=1,
            budget=_budget(),
        )
        assert pulled == manifest
        assert (dest_dir / "shards" / "part0.bin").read_bytes() == model_data
        assert (dest_dir / "config.json").read_bytes() == config_data
        assert latest_checkpoint(dest_dir) == manifest
    finally:
        s3.close()


def test_lint_zero_credentials_in_agent() -> None:
    lint_mod = _load_lint_module()
    assert lint_mod.lint_all() == []
    for forbidden in (
        "import boto3",
        'os.environ["AWS_SECRET_ACCESS_KEY"]',
        'os.environ["AWS_ACCESS_KEY_ID"]',
        'os.environ["R2_SECRET"]',
        'os.environ["S3_SECRET"]',
    ):
        problems = lint_mod.check_agent_credentials(forbidden)
        assert len(problems) == 1
