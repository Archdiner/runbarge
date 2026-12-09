from __future__ import annotations

import builtins
import hashlib
import io
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fakes import Box

from barge.akash.clock import SystemClock
from barge.akash.transport import RequestsTransport, Response
from barge.kernel.budget import ExecutionBudget
from barge.kernel.checkpoint import CheckpointFile, CheckpointManifest, PresignedGrant
from barge.kernel.outcome import InvalidInput
from barge.remote import agent as agent_module
from barge.remote.agent import Agent, BadRequest, _is_proc_zombie, pid_alive, proc_start
from barge.remote.client import BoxClient
from barge.remote.staging import contained, staged_dir
from barge.remote.sync import (
    _validate_grant,
    pull_checkpoint_local,
    pull_checkpoint_presigned,
    push_checkpoint_presigned,
)
from barge.surfaces.sdk.checkpoint import checkpoint
from barge.workflows.write.transfer import get_one


@pytest.fixture(autouse=True)
def _enable_experimental(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BARGE_EXPERIMENTAL", "1")


def _budget(seconds: float = 30.0) -> ExecutionBudget:
    clock = SystemClock()
    return ExecutionBudget(deadline=clock.now() + seconds, clock=clock)


def _manifest(epoch: int = 1, step: int = 10, run_id: str = "inst:run") -> CheckpointManifest:
    return CheckpointManifest(run_id=run_id, epoch=epoch, step=step, created_at=1000.0, files=())


def _grant(
    rel_path: str = "f.bin", epoch: int = 1, step: int = 10, expires_at: float = 2000.0
) -> PresignedGrant:
    return PresignedGrant(
        rel_path=rel_path, put_url="http://x/f.bin", expires_at=expires_at, epoch=epoch, step=step
    )


class _FixedClock:
    def __init__(self, t: float) -> None:
        self.t = t

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds


class _RecTransport:
    def __init__(self) -> None:
        self.puts: list[str] = []

    def send(
        self,
        method: str,
        url: str,
        *,
        timeout: float,
        headers: dict[str, str] | None = None,
        json_body: Any = None,
        data: bytes | None = None,
    ) -> Response:
        if method == "PUT":
            self.puts.append(url)
        return Response(200, b"")


class _ManifestTransport:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = json.dumps(payload).encode()

    def send(
        self,
        method: str,
        url: str,
        *,
        timeout: float,
        headers: dict[str, str] | None = None,
        json_body: Any = None,
        data: bytes | None = None,
    ) -> Response:
        return Response(200, self.payload)


def test_contained_rejects_symlink_ancestor_escape(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "link").symlink_to(outside, target_is_directory=True)
    with pytest.raises(InvalidInput):
        contained(root, "link/newsub/deep/evil.txt")


def test_checkpoint_rejects_symlink_ancestor_escape(tmp_path: Path) -> None:
    ckpt = tmp_path / "ckpt"
    ckpt.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (ckpt / "link").symlink_to(outside, target_is_directory=True)
    src = tmp_path / "src.txt"
    src.write_bytes(b"payload")
    with pytest.raises(InvalidInput):
        checkpoint(1, {"link/newsub/deep/evil.txt": src}, ckpt_dir=ckpt)
    assert not (outside / "newsub").exists()


def test_validate_grant_rejects_mismatched_step() -> None:
    manifest = _manifest(step=10)
    grant = _grant(step=11)
    with pytest.raises(InvalidInput):
        _validate_grant(grant, manifest, 1000.0, "f.bin", 1, "inst:run", "f.bin")


def test_validate_grant_rejects_mismatched_rel_path() -> None:
    manifest = _manifest()
    grant = _grant(rel_path="other.bin")
    with pytest.raises(InvalidInput):
        _validate_grant(grant, manifest, 1000.0, "f.bin", 1, "inst:run", "f.bin")


def test_validate_grant_rejects_cross_epoch() -> None:
    manifest = _manifest(epoch=1)
    grant = _grant(epoch=2)
    with pytest.raises(InvalidInput):
        _validate_grant(grant, manifest, 1000.0, "f.bin", 1, "inst:run", "f.bin")


def test_validate_grant_rejects_foreign_run_id() -> None:
    manifest = _manifest(run_id="inst:run")
    grant = _grant()
    with pytest.raises(InvalidInput):
        _validate_grant(grant, manifest, 1000.0, "f.bin", 1, "inst:other", "f.bin")


def test_push_rechecks_manifest_expiry_before_upload(tmp_path: Path) -> None:
    local = tmp_path / "ckpt"
    local.mkdir()
    data = b"checkpoint-shard"
    (local / "m.bin").write_bytes(data)
    sha = hashlib.sha256(data).hexdigest()
    manifest = CheckpointManifest(
        run_id="inst:run",
        epoch=1,
        step=5,
        created_at=1000.0,
        files=(CheckpointFile("m.bin", len(data), sha),),
    )
    now = 1000.0
    grants = {
        "m.bin": PresignedGrant("m.bin", "http://x/m.bin", now + 300.0, 1, 5),
    }
    manifest_grant = PresignedGrant("manifest.json", "http://x/manifest.json", 1100.0, 1, 5)
    budget = ExecutionBudget(deadline=1300.0, clock=_FixedClock(1200.0))
    rec = _RecTransport()
    with pytest.raises(InvalidInput):
        push_checkpoint_presigned(rec, local, manifest, grants, manifest_grant, now, budget)
    assert "http://x/m.bin" in rec.puts
    assert "http://x/manifest.json" not in rec.puts


def test_staged_dir_rejects_root_and_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.raises(InvalidInput), staged_dir(Path("/"), "tok"):
        pass
    with pytest.raises(InvalidInput), staged_dir(Path("."), "tok"):
        pass


def test_staged_dir_cleans_stage_when_swap_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dest = tmp_path / "dest"
    dest.mkdir()
    token = "tok456"
    stage = dest.with_name(f".{dest.name}.barge-get.{token}")
    old = dest.with_name(f".{dest.name}.barge-old.{token}")
    real_replace = os.replace

    def failing(src: str, dst: str, *args: Any, **kwargs: Any) -> None:
        if Path(dst) == old and Path(src) == dest:
            raise OSError("simulated swap failure")
        real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", failing)
    with pytest.raises(OSError), staged_dir(dest, token) as st:
        (st / "x.txt").write_text("x")
    assert not stage.exists()


def test_staged_dir_symlink_swap_does_not_follow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dest = tmp_path / "dest"
    dest.mkdir()
    important = tmp_path / "important"
    important.mkdir()
    (important / "keep.txt").write_text("precious")
    token = "tok123"
    old = dest.with_name(f".{dest.name}.barge-old.{token}")
    real_replace = os.replace

    def swapped(src: str, dst: str, *args: Any, **kwargs: Any) -> None:
        if Path(dst) == old and Path(src) == dest:
            old.symlink_to(important, target_is_directory=True)
            return
        real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", swapped)
    with staged_dir(dest, token) as stage:
        (stage / "new.txt").write_text("new")
    assert not old.exists() and not old.is_symlink()
    assert (important / "keep.txt").read_text() == "precious"
    assert (dest / "new.txt").read_text() == "new"


def test_get_one_root_paths(tmp_path: Path) -> None:
    box = Box(tmp_path / "w", tmp_path / "rt", "tok", "inst:run")
    box.start(fresh_boot=True)
    try:
        client = BoxClient(RequestsTransport(), box.url, "tok")
        attached = SimpleNamespace(record=SimpleNamespace(name="b"), client=client)
        (box.root / "hello.txt").write_text("hello")
        (box.root / "sub").mkdir()
        (box.root / "sub" / "inner.txt").write_text("inner")

        for remote in ("", ".", "/w", "/w/"):
            out = tmp_path / f"out-{remote.replace('/', '_')}"
            result = get_one(None, attached, remote, str(out), _budget())
            assert result["files"] == 2
            assert (out / "hello.txt").read_text() == "hello"
            assert (out / "sub" / "inner.txt").read_text() == "inner"

        subout = tmp_path / "sub-out"
        result = get_one(None, attached, "/w/sub", str(subout), _budget())
        assert result["files"] == 1
        assert (subout / "inner.txt").read_text() == "inner"
    finally:
        box.stop()
        box.kill_jobs()


def test_proc_start_and_is_proc_zombie(monkeypatch: pytest.MonkeyPatch) -> None:
    holder = {"stat": ""}
    real_open = builtins.open

    def fake_open(path: str, *args: Any, **kwargs: Any) -> Any:
        if str(path).startswith("/proc/"):
            return io.StringIO(holder["stat"])
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", fake_open)

    def stat(state: str) -> str:
        fields = f"{state} 1 1 1 0 -1 4194304 0 0 0 0 0 0 0 0 20 0 1 0 987654321 0 0 0 0 0 0 0"
        return f"12345 (python) {fields}"

    holder["stat"] = stat("S")
    assert proc_start(12345) == "987654321"
    assert _is_proc_zombie(12345) is False

    for state in ("Z", "X", "x"):
        holder["stat"] = stat(state)
        assert _is_proc_zombie(12345) is True
        assert proc_start(12345) == ""


def test_pid_alive_empty_start() -> None:
    proc = subprocess.Popen(["sleep", "30"])
    try:
        assert pid_alive(proc.pid, "") is True
    finally:
        proc.terminate()
        proc.wait()
    assert pid_alive(proc.pid, "") is False


def test_pid_alive_zombie_returns_false(monkeypatch: pytest.MonkeyPatch) -> None:
    proc = subprocess.Popen(["sleep", "30"])
    try:
        monkeypatch.setattr(agent_module, "_is_proc_zombie", lambda pid: True)
        assert pid_alive(proc.pid, "") is False
    finally:
        proc.terminate()
        proc.wait()


def test_commit_does_not_double_unquote(tmp_path: Path) -> None:
    agent = Agent(str(tmp_path / "w"), "tok", str(tmp_path / "rt"))
    upload = "a" * 16
    data = b"weights"
    sha = hashlib.sha256(data).hexdigest()
    agent.put(
        "model%2520v1.pt",
        {"upload": upload, "offset": "0", "total": str(len(data))},
        data,
    )
    agent.commit({"path": "model%20v1.pt", "upload": upload, "sha": sha})
    assert (tmp_path / "w" / "model%20v1.pt").read_bytes() == data


def test_late_chunk_after_commit_is_conflict(tmp_path: Path) -> None:
    agent = Agent(str(tmp_path / "w"), "tok", str(tmp_path / "rt"))
    upload = "b" * 16
    data = b"chunk-data"
    sha = hashlib.sha256(data).hexdigest()
    agent.put("x", {"upload": upload, "offset": "0", "total": str(len(data))}, data)
    agent.commit({"path": "x", "upload": upload, "sha": sha})
    with pytest.raises(BadRequest) as ctx:
        agent.put("x", {"upload": upload, "offset": "0", "total": str(len(data))}, data)
    assert ctx.value.code == 409
    assert (tmp_path / "w" / "x").read_bytes() == data
    assert not any("barge-part" in p.name for p in (tmp_path / "w").iterdir())


def test_committed_set_is_bounded(tmp_path: Path) -> None:
    agent = Agent(str(tmp_path / "w"), "tok", str(tmp_path / "rt"))
    for i in range(1100):
        agent._note_committed(f"{i:016x}")
    assert len(agent.committed) <= 1024


def test_pull_local_rejects_future_epoch(tmp_path: Path) -> None:
    box = Box(tmp_path / "w", tmp_path / "rt", "tok", "inst:run")
    box.start(fresh_boot=True)
    try:
        client = BoxClient(RequestsTransport(), box.url, "tok")
        ckpt = box.root / "ckpt"
        ckpt.mkdir(parents=True, exist_ok=True)
        (ckpt / "m.bin").write_bytes(b"future")
        checkpoint(5, [ckpt / "m.bin"], ckpt_dir=ckpt, epoch=2, run_id="inst:run")
        with pytest.raises(InvalidInput):
            pull_checkpoint_local(client, "ckpt", tmp_path / "store", 1, _budget())
    finally:
        box.stop()
        box.kill_jobs()


def test_pull_local_rejects_foreign_run_id(tmp_path: Path) -> None:
    box = Box(tmp_path / "w", tmp_path / "rt", "tok", "inst:run")
    box.start(fresh_boot=True)
    try:
        client = BoxClient(RequestsTransport(), box.url, "tok")
        ckpt = box.root / "ckpt"
        ckpt.mkdir(parents=True, exist_ok=True)
        (ckpt / "m.bin").write_bytes(b"foreign")
        checkpoint(5, [ckpt / "m.bin"], ckpt_dir=ckpt, epoch=1, run_id="inst:other")
        with pytest.raises(InvalidInput):
            pull_checkpoint_local(
                client, "ckpt", tmp_path / "store", 1, _budget(), expected_run_id="inst:run"
            )
    finally:
        box.stop()
        box.kill_jobs()


def test_pull_presigned_rejects_future_epoch(tmp_path: Path) -> None:
    transport = _ManifestTransport(_manifest(epoch=2).to_dict())
    with pytest.raises(InvalidInput):
        pull_checkpoint_presigned(
            transport, "http://x/manifest.json", {}, tmp_path / "dest", 1, _budget()
        )


def test_pull_presigned_rejects_foreign_run_id(tmp_path: Path) -> None:
    transport = _ManifestTransport(_manifest(run_id="foreign").to_dict())
    with pytest.raises(InvalidInput):
        pull_checkpoint_presigned(
            transport,
            "http://x/manifest.json",
            {},
            tmp_path / "dest",
            1,
            _budget(),
            expected_run_id="inst:run",
        )


def test_pull_presigned_rejects_stale_epoch(tmp_path: Path) -> None:
    transport = _ManifestTransport(_manifest(epoch=0, step=99).to_dict())
    with pytest.raises(InvalidInput):
        pull_checkpoint_presigned(
            transport, "http://x/manifest.json", {}, tmp_path / "dest", 1, _budget()
        )
    assert not (tmp_path / "dest").exists()


def test_pull_local_rejects_run_id_that_differs_from_stored_latest(tmp_path: Path) -> None:
    box = Box(tmp_path / "w", tmp_path / "rt", "tok", "inst:run")
    box.start(fresh_boot=True)
    try:
        client = BoxClient(RequestsTransport(), box.url, "tok")
        store = tmp_path / "store"
        ckpt = box.root / "ckpt"
        ckpt.mkdir(parents=True, exist_ok=True)
        (ckpt / "m.bin").write_bytes(b"first")
        checkpoint(5, [ckpt / "m.bin"], ckpt_dir=ckpt, epoch=1, run_id="inst:run")
        assert pull_checkpoint_local(client, "ckpt", store, 1, _budget()) is not None

        (ckpt / "m.bin").write_bytes(b"second")
        checkpoint(6, [ckpt / "m.bin"], ckpt_dir=ckpt, epoch=1, run_id="inst:other")
        with pytest.raises(InvalidInput):
            pull_checkpoint_local(client, "ckpt", store, 1, _budget())

        stored = json.loads((store / "latest.json").read_text(encoding="utf-8"))
        assert stored["run_id"] == "inst:run"
        assert stored["step"] == 5
    finally:
        box.stop()
        box.kill_jobs()


def test_pull_presigned_rejects_run_id_that_differs_from_stored_latest(tmp_path: Path) -> None:
    dest = tmp_path / "dest"
    first = _ManifestTransport(_manifest(epoch=1, step=5, run_id="inst:run").to_dict())
    assert (
        pull_checkpoint_presigned(first, "http://x/manifest.json", {}, dest, 1, _budget())
        is not None
    )

    second = _ManifestTransport(_manifest(epoch=1, step=6, run_id="inst:other").to_dict())
    with pytest.raises(InvalidInput):
        pull_checkpoint_presigned(second, "http://x/manifest.json", {}, dest, 1, _budget())

    stored = json.loads((dest / "manifest.json").read_text(encoding="utf-8"))
    assert stored["run_id"] == "inst:run"
    assert stored["step"] == 5
