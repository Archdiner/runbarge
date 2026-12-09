from __future__ import annotations

import hashlib
import os
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
from fakes import Box

from barge.akash.clock import SystemClock
from barge.akash.ops import TransientError
from barge.akash.transport import RequestsTransport
from barge.kernel.budget import ExecutionBudget
from barge.kernel.checkpoint import CheckpointFile, PresignedGrant, validate_rel_path
from barge.kernel.ids import job_name
from barge.kernel.outcome import InvalidInput, Kind
from barge.kernel.state import ProviderObs
from barge.remote import agent as agent_module
from barge.remote.agent import Agent, BadRequest
from barge.remote.client import BoxClient, ProviderUnreachable
from barge.surfaces.sdk.checkpoint import checkpoint, latest_checkpoint
from barge.workflows.outcomes import to_outcome


def _budget(seconds: float = 30.0) -> ExecutionBudget:
    clock = SystemClock()
    return ExecutionBudget(deadline=clock.now() + seconds, clock=clock)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _wait_for(predicate: Any, timeout: float = 10.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("condition did not become true")


def _wait_lines(path: Path, count: int, timeout: float = 10.0) -> None:
    _wait_for(lambda: path.exists() and len(path.read_text().splitlines()) >= count, timeout)


def _wait_exit(client: BoxClient, name: str, timeout: float = 10.0) -> dict[str, Any]:
    holder: dict[str, Any] = {}

    def done() -> bool:
        info = client.job(job_name(name), _budget())
        if info is not None and not info["running"]:
            holder.update(info)
            return True
        return False

    _wait_for(done, timeout)
    return holder


def _hidden(base: Path) -> list[str]:
    return sorted(p.name for p in base.rglob("*") if p.name.startswith("."))


class _NoSleepClock:
    def __init__(self) -> None:
        self.t = 0.0

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds


class _FailingTransport:
    def __init__(self, exc: BaseException) -> None:
        self.exc = exc
        self.calls = 0

    def send(
        self,
        method: str,
        url: str,
        *,
        timeout: float,
        headers: dict[str, str] | None = None,
        json_body: Any = None,
        data: bytes | None = None,
    ) -> Any:
        self.calls += 1
        raise self.exc


def _job_record(name: str, pid: int, boot_id: str, *, resume: bool = False) -> dict[str, Any]:
    return {
        "name": name,
        "job_id": "0" * 16,
        "idempotency_key": "key",
        "box_id": "inst:b",
        "command_sha256": "0" * 64,
        "cmd": "sleep 30",
        "resume": resume,
        "pid": pid,
        "pid_start": "",
        "boot_id": boot_id,
        "state": "running",
        "exit_code": None,
        "kill_requested": False,
        "restarts": 0,
        "started": time.time(),
    }


# C2-1: --setup must run once per container boot, not once per /w volume.


def test_setup_reruns_after_container_restart_but_not_agent_restart(tmp_path: Path) -> None:
    box = Box(
        tmp_path / "w",
        tmp_path / "rt",
        "tok",
        "inst:run",
        setup="echo setup >> setups.txt",
    )
    box.start(fresh_boot=True)
    marker = box.root / "setups.txt"
    try:
        _wait_lines(marker, 1)
        first_boot = box.agent.boot_id if box.agent is not None else ""
        assert first_boot

        box.stop()
        box.start(fresh_boot=False)
        assert box.agent is not None and box.agent.boot_id == first_boot
        time.sleep(0.3)
        assert len(marker.read_text().splitlines()) == 1

        box.stop()
        box.kill_jobs()
        box.start(fresh_boot=True)
        assert box.agent is not None and box.agent.boot_id != first_boot
        _wait_lines(marker, 2)
        time.sleep(0.3)
        assert len(marker.read_text().splitlines()) == 2
    finally:
        box.stop()
        box.kill_jobs()


def test_setup_reruns_when_volume_record_belongs_to_another_box(tmp_path: Path) -> None:
    root = tmp_path / "w"
    runtime = tmp_path / "rt"
    setup = "echo setup >> setups.txt"
    Agent(str(root), "tok", str(runtime), box_id="inst:a", setup=setup)
    marker = root / "setups.txt"
    _wait_lines(marker, 1)

    Agent(str(root), "tok", str(runtime), box_id="inst:b", setup=setup)
    _wait_lines(marker, 2)


# C2-2: a shared /w must not shadow a new box's jobs or kill an old boot's pid.


def test_shared_volume_does_not_shadow_new_box_job(tmp_path: Path) -> None:
    box = Box(tmp_path / "w", tmp_path / "rt", "tok", "inst:a")
    box.start(fresh_boot=True)
    try:
        client = BoxClient(RequestsTransport(), box.url, "tok")
        client.run(job_name("j"), "echo old >> old.txt; sleep 30", False, "key-a", _budget())
        _wait_for(lambda: (box.root / "old.txt").exists())

        box.stop()
        box.kill_jobs()
        box.run = "inst:b"
        box.start(fresh_boot=True)
        client = BoxClient(RequestsTransport(), box.url, "tok")

        assert client.job(job_name("j"), _budget()) is None
        assert "j" not in client.jobs(_budget())

        started = client.run(job_name("j"), "echo new >> new.txt", False, "key-b", _budget())
        assert started["existing"] is False
        info = _wait_exit(client, "j")
        assert info["exit"] == 0
        assert (box.root / "new.txt").read_text().strip() == "new"
        assert (box.root / "old.txt").read_text().strip() == "old"
    finally:
        box.stop()
        box.kill_jobs()


def test_kill_never_signals_pid_from_older_boot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = Agent(str(tmp_path / "w"), "tok", str(tmp_path / "rt"), box_id="inst:b")
    proc = subprocess.Popen(["sleep", "30"])
    calls: list[tuple[int, int]] = []

    def record(pid: int, sig: int) -> None:
        calls.append((pid, sig))

    monkeypatch.setattr(agent_module.os, "killpg", record)
    try:
        agent._save(_job_record("old", proc.pid, "deadbeefdeadbeef", resume=True))
        result = agent.kill("old")
        assert result == {"state": "lost", "already": True}
        assert calls == []
        assert proc.poll() is None
        record = agent._load("old")
        assert record is not None
        assert record["state"] == "lost"
    finally:
        proc.terminate()
        proc.wait()


def test_stale_resume_job_is_not_stuck_running(tmp_path: Path) -> None:
    agent = Agent(str(tmp_path / "w"), "tok", str(tmp_path / "rt"), box_id="inst:b")
    agent._save(_job_record("resume", 999_999, "deadbeefdeadbeef", resume=True))
    view = agent.job_view("resume", 0)
    assert view["state"] == "lost"
    assert view["running"] is False


def test_foreign_box_record_is_not_visible(tmp_path: Path) -> None:
    agent = Agent(str(tmp_path / "w"), "tok", str(tmp_path / "rt"), box_id="inst:b")
    record = _job_record("shared", 999_999, agent.boot_id)
    record["box_id"] = "inst:a"
    agent._save(record)
    with pytest.raises(BadRequest) as ctx:
        agent.job_view("shared", 0)
    assert ctx.value.code == 404


# C2-3: checkpoint() must never damage the previous checkpoint on a failed run.


def _seed_checkpoint(base: Path, src: Path, step: int) -> None:
    checkpoint(step, {"weights/model.pt": src}, ckpt_dir=base, epoch=1, run_id="inst:run")


def test_checkpoint_missing_source_keeps_previous(tmp_path: Path) -> None:
    base = tmp_path / "ckpt"
    src = tmp_path / "model.pt"
    src.write_bytes(b"v1")
    _seed_checkpoint(base, src, 1)
    src.write_bytes(b"v2")

    with pytest.raises(InvalidInput):
        checkpoint(
            2,
            {"weights/model.pt": src, "missing.pt": tmp_path / "nope.pt"},
            ckpt_dir=base,
            epoch=1,
            run_id="inst:run",
        )

    verified = latest_checkpoint(base)
    assert verified is not None and verified.step == 1
    assert (base / "weights" / "model.pt").read_bytes() == b"v1"
    assert _hidden(base) == []


def test_checkpoint_enospc_writing_manifest_keeps_previous(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / "ckpt"
    src = tmp_path / "model.pt"
    src.write_bytes(b"v1")
    _seed_checkpoint(base, src, 1)
    src.write_bytes(b"v2")

    real_fsync = os.fsync
    calls = {"n": 0}

    def flaky_fsync(fd: int) -> None:
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError(28, "No space left on device")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", flaky_fsync)
    with pytest.raises(OSError):
        checkpoint(2, {"weights/model.pt": src}, ckpt_dir=base, epoch=1, run_id="inst:run")

    verified = latest_checkpoint(base)
    assert verified is not None and verified.step == 1
    assert (base / "weights" / "model.pt").read_bytes() == b"v1"
    assert _hidden(base) == []


def test_checkpoint_commit_failure_rolls_back_every_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / "ckpt"
    model = tmp_path / "model.pt"
    extra = tmp_path / "extra.bin"
    model.write_bytes(b"v1")
    _seed_checkpoint(base, model, 1)
    model.write_bytes(b"v2")
    extra.write_bytes(b"extra")

    real_replace = os.replace

    def failing(src: str | os.PathLike[str], dst: str | os.PathLike[str], *args: Any) -> None:
        if ".barge-stage-" in Path(src).name and Path(dst).name == "extra.bin":
            raise OSError(28, "No space left on device")
        real_replace(src, dst, *args)

    monkeypatch.setattr(os, "replace", failing)
    with pytest.raises(OSError):
        checkpoint(
            2,
            {"weights/model.pt": model, "extra.bin": extra},
            ckpt_dir=base,
            epoch=1,
            run_id="inst:run",
        )

    verified = latest_checkpoint(base)
    assert verified is not None and verified.step == 1
    assert (base / "weights" / "model.pt").read_bytes() == b"v1"
    assert not (base / "extra.bin").exists()
    assert _hidden(base) == []


def test_checkpoint_preserves_nested_destinations(tmp_path: Path) -> None:
    base = tmp_path / "ckpt"
    src = tmp_path / "model.pt"
    data = b"nested-weights"
    src.write_bytes(data)
    manifest = checkpoint(
        3, {"weights/deep/model.pt": src}, ckpt_dir=base, epoch=1, run_id="inst:run"
    )
    assert manifest.files[0].rel_path == "weights/deep/model.pt"
    assert (base / "weights" / "deep" / "model.pt").read_bytes() == data
    assert _hidden(base) == []


# C2-4: checkpoint payloads may not claim the reserved manifest names.


def test_validate_rel_path_rejects_reserved_names() -> None:
    for reserved in ("manifest.json", "latest.json"):
        with pytest.raises(InvalidInput) as ctx:
            validate_rel_path(reserved)
        assert "reserved name" in str(ctx.value)
        with pytest.raises(InvalidInput):
            CheckpointFile(reserved, 1, _sha(b"x"))
    assert validate_rel_path("nested/manifest.json") == "nested/manifest.json"
    PresignedGrant("manifest.json", "http://x/manifest.json", 10.0, 1, 2)


def test_checkpoint_rejects_reserved_payload_name(tmp_path: Path) -> None:
    base = tmp_path / "ckpt"
    src = tmp_path / "model.pt"
    src.write_bytes(b"v1")
    _seed_checkpoint(base, src, 1)

    with pytest.raises(InvalidInput) as ctx:
        checkpoint(2, {"manifest.json": src}, ckpt_dir=base, epoch=1, run_id="inst:run")
    assert "reserved name" in str(ctx.value)
    verified = latest_checkpoint(base)
    assert verified is not None and verified.step == 1


# D-6: `sh` transport and deadline failures are box_unreachable, not Akash.


def test_sh_transport_failure_is_box_unreachable() -> None:
    client = BoxClient(
        _FailingTransport(TransientError(0, "connection refused")), "http://x", "tok"
    )
    with pytest.raises(ProviderUnreachable) as ctx:
        client.sh("true", 5, _budget())
    assert ctx.value.obs is ProviderObs.TIMEOUT
    outcome = to_outcome(ctx.value)
    assert outcome is not None
    assert outcome.kind is Kind.BOX_UNREACHABLE
    assert outcome.exit_code == 4


def test_sh_expired_deadline_is_box_unreachable() -> None:
    client = BoxClient(_FailingTransport(TransientError(0, "unused")), "http://x", "tok")
    with pytest.raises(ProviderUnreachable) as ctx:
        client.sh("true", 5, _budget(0))
    outcome = to_outcome(ctx.value)
    assert outcome is not None
    assert outcome.kind is Kind.BOX_UNREACHABLE


# D-7: `put` chunk failures are box_unreachable, not a start failure.


def test_put_transport_failure_is_box_unreachable(tmp_path: Path) -> None:
    local = tmp_path / "payload.bin"
    local.write_bytes(b"payload")
    clock = _NoSleepClock()
    budget = ExecutionBudget(deadline=60.0, clock=clock)
    transport = _FailingTransport(TransientError(0, "connection reset"))
    client = BoxClient(transport, "http://x", "tok")

    with pytest.raises(ProviderUnreachable) as ctx:
        client.put(local, "payload.bin", budget)
    assert ctx.value.obs is ProviderObs.TIMEOUT
    assert transport.calls >= 1
    outcome = to_outcome(ctx.value)
    assert outcome is not None
    assert outcome.kind is Kind.BOX_UNREACHABLE
    assert outcome.exit_code == 4


def test_put_expired_deadline_is_box_unreachable(tmp_path: Path) -> None:
    local = tmp_path / "payload.bin"
    local.write_bytes(b"payload")
    client = BoxClient(_FailingTransport(TransientError(0, "unused")), "http://x", "tok")
    with pytest.raises(ProviderUnreachable) as ctx:
        client.put(local, "payload.bin", _budget(0))
    outcome = to_outcome(ctx.value)
    assert outcome is not None
    assert outcome.kind is Kind.BOX_UNREACHABLE
