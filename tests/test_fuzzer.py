from __future__ import annotations

import contextlib
import hashlib
import shutil
import sqlite3
import tempfile
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fakes import KEY, Deployment, FakeAkash, FakeClock, make_env
from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule, run_state_machine_as_test

from barge.akash.ops import TransientError
from barge.akash.transport import RequestsTransport, Response
from barge.kernel.ids import box_name, job_name, rel_remote_path
from barge.kernel.outcome import DownloadFailed, Failure, Kind
from barge.kernel.spec import BoxSpec
from barge.kernel.state import BoxPhase
from barge.kernel.tags import Owner, read_tag
from barge.remote.client import AgentError, BoxClient, ProviderUnreachable
from barge.remote.staging import contained, local_target, staged_dir
from barge.workflows.attach import attach
from barge.workflows.env import WriteEnv
from barge.workflows.read import boxes as read_boxes
from barge.workflows.read import remote as read_remote
from barge.workflows.write import down, fleet, jobs, transfer, up

CPU = BoxSpec(gpus=0, cpu=1, mem="1Gi", disk="2Gi", hours=1, max_usd_hr=0.05, retries=0)

NAMES = ("alpha", "beta", "gamma")

FAULTS = (
    "provider_404",
    "close_stuck",
    "close_missing",
    "post_ambiguous",
    "no_bids",
)

TIGHT = {
    "bid_wait_s": 2.0,
    "bid_poll_s": 1.0,
    "poll_s": 0.5,
    "close_verify_s": 6.0,
    "orphan_grace_s": 10.0,
    "agent_grace_s": 2.0,
    "start_timeout_min": 1.0,
    "gpu_start_timeout_min": 1.0,
}

FOREIGN_INSTALL = "1111111111111111"
FOREIGN_TOKEN = "2222222222222222"


@pytest.fixture(autouse=True)
def isolated_home(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The box agent runs jobs through a login shell. Point HOME at an empty
    # directory so host profiles cannot slow every job down.
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))


@pytest.fixture(autouse=True)
def fast_server_shutdown(monkeypatch: pytest.MonkeyPatch) -> None:
    # The fake box server starts with serve_forever() defaults, so shutdown
    # waits up to 0.5s for the poll loop. Tighten the poll only; the server and
    # its handler are still the real in-process agent.
    original = ThreadingHTTPServer.serve_forever

    def serve_forever(self: ThreadingHTTPServer, poll_interval: float = 0.01) -> None:
        original(self, poll_interval)

    monkeypatch.setattr(ThreadingHTTPServer, "serve_forever", serve_forever)


class Harness:
    def __init__(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="barge-fuzz-"))
        self.clock = FakeClock(real_fraction=0.0)
        self.akash = FakeAkash(self.clock, self.root)
        self.said: list[str] = []
        self.env = make_env(self.root, self.akash, self.clock, self.said, **TIGHT)

    def close(self) -> None:
        self.akash.shutdown()
        shutil.rmtree(self.root, ignore_errors=True)

    def __enter__(self) -> Harness:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def add_foreign(akash: FakeAkash) -> str:
    akash.next_dseq += 1
    which = str(akash.next_dseq)
    sdl = (
        'version: "2.0"\n'
        "services:\n"
        "  box:\n"
        "    env:\n"
        "      - BOX_TOKEN=never-used\n"
        "profiles:\n"
        "  placement:\n"
        f"    dcloud-{FOREIGN_INSTALL}-{FOREIGN_TOKEN}:\n"
        "      pricing: {}\n"
    )
    akash.deployments[which] = Deployment(which, sdl)
    return which


def db_path(env: WriteEnv) -> Path:
    return env.root / "store.db"


def rows(env: WriteEnv, sql: str, args: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    conn = sqlite3.connect(f"file:{db_path(env)}?mode=ro", uri=True, timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, args)]
    finally:
        conn.close()


def snapshot(env: WriteEnv) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    return (
        rows(env, "SELECT * FROM runs ORDER BY run_id"),
        rows(env, "SELECT * FROM attempts ORDER BY run_id, epoch"),
    )


def live_box_records(env: WriteEnv) -> list[Any]:
    reader = env.reader()
    try:
        return [r for r in reader.live_runs() if r.kind == "box"]
    finally:
        reader.close()


def box_root(akash: FakeAkash, env: WriteEnv, name: str) -> Path:
    reader = env.reader()
    try:
        record = reader.live_box(box_name(name))
    finally:
        reader.close()
    assert record is not None
    ready = record.ready
    assert ready is not None and ready.dseq is not None
    box = akash.deployments[ready.dseq].box
    assert box is not None
    return box.root


def own_active(akash: FakeAkash, env: WriteEnv) -> list[Any]:
    return [
        dep
        for dep in akash.active()
        if read_tag(dep.sdl, env.installation).owner is Owner.THIS_INSTALL
    ]


class FuzzMachine(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.harness = Harness()
        self.env = self.harness.env
        self.akash = self.harness.akash
        self.foreign = add_foreign(self.akash)
        self.counter = 0

    def teardown(self) -> None:
        self.harness.close()

    def _live(self) -> list[Any]:
        return live_box_records(self.env)

    def _ready(self, name: str) -> tuple[Any, Any] | None:
        reader = self.env.reader()
        try:
            record = reader.live_box(box_name(name))
        finally:
            reader.close()
        if record is None or record.ready is None:
            return None
        ready = record.ready
        health = self.env.box(ready.url, ready.token).probe(2.0)
        if health is None:
            return None
        return record, health

    def _attached(self, name: str) -> Any:
        try:
            return attach(self.env, box_name(name))
        except Failure:
            return None

    def _await_job(self, box: Any, name: str, limit: float = 1.0) -> dict[str, Any] | None:
        info: dict[str, Any] | None = None
        deadline = time.monotonic() + limit
        while time.monotonic() < deadline:
            info = box.client.job(job_name(name), self.env.budget(20), tail=0)
            if info is not None and info.get("state") in ("exited", "killed", "lost"):
                return info
            time.sleep(0.005)
        return info

    @rule(name=st.sampled_from(NAMES))
    def up_box(self, name: str) -> None:
        try:
            record = up.start_box(self.env, box_name(name), CPU, self.env.budget(180))
        except Failure:
            return
        assert record.ended is None
        current = [r for r in self._live() if r.name == box_name(name) and r.ended is None]
        assert len(current) == 1

    @rule(fault=st.sampled_from(FAULTS))
    def inject_fault(self, fault: str) -> None:
        setattr(self.akash.faults, fault, True)

    @rule()
    def clear_faults(self) -> None:
        for fault in FAULTS:
            setattr(self.akash.faults, fault, False)

    @rule()
    def list_boxes_is_read_only(self) -> None:
        before = snapshot(self.env)
        outcome = read_boxes.ls(self.env, self.env.budget(60))
        assert snapshot(self.env) == before
        assert outcome.kind in (Kind.OK, Kind.PARTIAL_INVENTORY)
        assert outcome.data["ours_open"] == len(self._live())

    @rule()
    def canary_accounts_for_every_active_deployment(self) -> None:
        outcome = read_boxes.canary(self.env, self.env.budget(60))
        active = self.akash.active()
        assert outcome.data["active"] == len(active)
        flagged = {
            item["dseq"] for item in outcome.data["unexpected"] + outcome.data["closed_but_active"]
        }
        unexpected = {item["dseq"]: item for item in outcome.data["unexpected"]}
        for dep in active:
            tag = read_tag(dep.sdl, self.env.installation)
            if tag.owner is Owner.THIS_INSTALL:
                assert dep.dseq not in flagged, dep.dseq
            else:
                assert dep.dseq in unexpected, dep.dseq
                assert unexpected[dep.dseq]["owner"] == tag.owner.value
        assert outcome.kind in (Kind.OK, Kind.UNEXPECTED_SPEND)

    @rule(name=st.one_of(st.none(), st.sampled_from(NAMES)))
    def list_jobs(self, name: str | None) -> None:
        ready = [
            r
            for r in self._live()
            if (name is None or r.name == name)
            and r.current is not None
            and r.current.phase is BoxPhase.READY
        ]
        try:
            outcome = read_remote.jobs(
                self.env, None if name is None else box_name(name), self.env.budget(60)
            )
        except Failure:
            return
        if self.akash.faults.provider_404 and ready:
            assert outcome.kind is Kind.PARTIAL_INVENTORY
            assert outcome.data["unreachable_boxes"]
        else:
            assert outcome.kind in (Kind.OK, Kind.PARTIAL_INVENTORY)

    @rule(name=st.sampled_from(NAMES), payload=st.binary(max_size=512))
    def put_get_roundtrip(self, name: str, payload: bytes) -> None:
        if self.akash.faults.provider_404:
            return
        found = self._ready(name)
        if found is None:
            return
        record, _ = found
        assert record.ready is not None and record.ready.dseq is not None
        self.counter += 1
        remote = f"round/{self.counter}.bin"
        local = self.harness.root / f"in-{self.counter}.bin"
        local.write_bytes(payload)
        put = transfer.put(self.env, box_name(name), str(local), remote, self.env.budget(60))
        assert put.data["bytes"] == len(payload)
        root = box_root(self.akash, self.env, name)
        stored = root / remote
        assert stored.read_bytes() == payload
        assert (
            hashlib.sha256(stored.read_bytes()).hexdigest() == hashlib.sha256(payload).hexdigest()
        )
        assert not list(root.rglob("*barge-part*"))
        dest = self.harness.root / f"out-{self.counter}.bin"
        got = transfer.get(self.env, box_name(name), remote, str(dest), self.env.budget(60))
        assert got.data["bytes"] == len(payload)
        assert dest.read_bytes() == payload

    @rule(
        name=st.sampled_from(NAMES),
        remote=st.sampled_from(("../escape", "a/../b", "/w/../etc/passwd", "/etc/passwd")),
    )
    def put_escape_payload(self, name: str, remote: str) -> None:
        if self.akash.faults.provider_404:
            return
        if self._ready(name) is None:
            return
        local = self.harness.root / "escape-payload"
        local.write_bytes(b"must stay inside")
        root = box_root(self.akash, self.env, name).resolve()
        with contextlib.suppress(Failure):
            transfer.put(self.env, box_name(name), str(local), remote, self.env.budget(60))
        if remote == "/etc/passwd":
            target = (root / "etc" / "passwd").resolve()
            assert target.is_file()
            assert root in target.parents
            assert target.read_bytes() == b"must stay inside"
        else:
            assert not (self.harness.root / "escape").exists()
            assert not (root.parent / "escape").exists()

    @rule(
        name=st.sampled_from(NAMES),
        job=st.sampled_from(("one", "two")),
        cmd=st.sampled_from(("true", "echo hi", "exit 3")),
    )
    def execute_job(self, name: str, job: str, cmd: str) -> None:
        if self.akash.faults.provider_404:
            return
        if self._ready(name) is None:
            return
        try:
            jobs.exec_job(self.env, box_name(name), job_name(job), cmd, False, self.env.budget(30))
        except Failure:
            return
        attached = self._attached(name)
        assert attached is not None
        info = self._await_job(attached, job)
        assert info is not None and info["state"] == "exited"
        expected = 3 if cmd == "exit 3" else 0
        assert info["exit"] == expected
        job_id = info["job_id"]
        again = jobs.exec_job(
            self.env, box_name(name), job_name(job), cmd, False, self.env.budget(30)
        )
        assert again.data["existing"] is True
        fresh = attached.client.job(job_name(job), self.env.budget(20), tail=0)
        assert fresh is not None
        assert fresh["job_id"] == job_id
        assert fresh["exit"] == expected
        with pytest.raises(Failure):
            jobs.exec_job(
                self.env,
                box_name(name),
                job_name(job),
                "echo a different command",
                False,
                self.env.budget(30),
            )

    @rule(name=st.sampled_from(NAMES), job=st.sampled_from(("kill-one", "kill-two")))
    def kill_running_job(self, name: str, job: str) -> None:
        if self.akash.faults.provider_404:
            return
        if self._ready(name) is None:
            return
        try:
            jobs.exec_job(
                self.env, box_name(name), job_name(job), "sleep 30", False, self.env.budget(30)
            )
        except Failure:
            return
        killed = jobs.kill(self.env, box_name(name), job_name(job), self.env.budget(30))
        assert killed.data["state"] in ("killing", "running", "exited", "killed", "lost")
        attached = self._attached(name)
        assert attached is not None
        info = self._await_job(attached, job)
        assert info is not None
        assert info["state"] in ("killed", "lost")

    @rule(name=st.sampled_from(NAMES), mode=st.sampled_from(("container", "agent")))
    def restart(self, name: str, mode: str) -> None:
        if self.akash.faults.provider_404:
            return
        if self._ready(name) is None:
            return
        reader = self.env.reader()
        try:
            record = reader.live_box(box_name(name))
        finally:
            reader.close()
        assert record is not None and record.ready is not None
        ready = record.ready
        assert ready.dseq is not None
        deployment = self.akash.deployments[ready.dseq]
        assert deployment.box is not None
        before = BoxClient(RequestsTransport(), deployment.box.url, ready.token)
        first = before.health(self.env.budget(20))
        if mode == "container":
            self.akash.restart_container(ready.dseq)
            assert deployment.box is not None
            after = BoxClient(RequestsTransport(), deployment.box.url, ready.token)
            second = after.health(self.env.budget(20))
            assert second.boot_id != first.boot_id
            return
        prior = BoxClient(RequestsTransport(), deployment.box.url, ready.token).jobs(
            self.env.budget(20)
        )
        self.akash.restart_agent_only(ready.dseq)
        assert deployment.box is not None
        after = BoxClient(RequestsTransport(), deployment.box.url, ready.token)
        second = after.health(self.env.budget(20))
        assert second.boot_id == first.boot_id
        now = after.jobs(self.env.budget(20))
        for job, view in prior.items():
            assert now[job]["job_id"] == view["job_id"]
            assert now[job]["pid"] == view["pid"]

    @rule(name=st.sampled_from(NAMES))
    def close_box(self, name: str) -> None:
        reader = self.env.reader()
        try:
            record = reader.live_box(box_name(name))
        finally:
            reader.close()
        if record is None:
            return
        dseqs = {
            attempt.dseq
            for attempt in record.attempts
            if attempt.dseq is not None and attempt.phase is not BoxPhase.CLOSED
        }
        try:
            down.down(self.env, box_name(name), self.env.budget(120))
        except Failure:
            after = self.env.reader()
            try:
                current = after.live_box(box_name(name))
            finally:
                after.close()
            if current is not None:
                for attempt in current.attempts:
                    if attempt.dseq in dseqs:
                        assert attempt.phase is not BoxPhase.CLOSED
            return
        reader = self.env.reader()
        try:
            assert reader.live_box(box_name(name)) is None
        finally:
            reader.close()

    @rule()
    def gc_dry_run_never_closes_or_writes(self) -> None:
        active_before = {d.dseq for d in self.akash.active()}
        before = snapshot(self.env)
        outcome = fleet.gc(self.env, False, self.env.budget(120))
        assert outcome.data["applied"] is False
        assert {d.dseq for d in self.akash.active()} == active_before
        assert snapshot(self.env) == before

    @rule(fault=st.sampled_from(("close_stuck", "close_missing")))
    def gc_with_close_fault_never_marks_closed(self, fault: str) -> None:
        live = self._live()
        if not live:
            return
        active_on_chain = {d.dseq for d in self.akash.active()}
        dseqs = {
            attempt.dseq
            for record in live
            for attempt in record.attempts
            if attempt.dseq is not None
            and (fault == "close_missing" or attempt.dseq in active_on_chain)
        }
        if not dseqs:
            return
        setattr(self.akash.faults, fault, True)
        with contextlib.suppress(Failure):
            fleet.gc(self.env, True, self.env.budget(120))
        for row in rows(self.env, "SELECT dseq, phase FROM attempts WHERE dseq IS NOT NULL"):
            if row["dseq"] in dseqs:
                assert row["phase"] != BoxPhase.CLOSED.value

    @rule()
    def recover_and_gc_leaves_no_own_deployment(self) -> None:
        self.clear_faults()
        for record in self._live():
            with contextlib.suppress(Failure):
                down.down(self.env, record.name, self.env.budget(120))
        self.harness.clock.sleep(TIGHT["orphan_grace_s"] + 1.0)
        with contextlib.suppress(Failure):
            fleet.gc(self.env, True, self.env.budget(120))
        assert own_active(self.akash, self.env) == []
        foreign = self.akash.deployments[self.foreign]
        assert foreign.state == "active"

    @invariant()
    def every_deployment_is_accounted_for(self) -> None:
        conn = sqlite3.connect(f"file:{db_path(self.env)}?mode=ro", uri=True, timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            runs = [dict(r) for r in conn.execute("SELECT run_id, name, ended FROM runs")]
            tracked = {
                str(r["dseq"])
                for r in conn.execute(
                    "SELECT a.dseq FROM attempts a JOIN runs r ON r.run_id = a.run_id "
                    "WHERE r.ended IS NULL AND a.dseq IS NOT NULL"
                )
            }
        finally:
            conn.close()
        run_ids = {str(r["run_id"]) for r in runs}
        live_run_ids = {str(r["run_id"]) for r in runs if r["ended"] is None}
        live_names: dict[str, int] = {}
        for row in runs:
            if row["ended"] is None and str(row["name"]):
                live_names[str(row["name"])] = live_names.get(str(row["name"]), 0) + 1
        assert all(count <= 1 for count in live_names.values()), live_names
        for dep in self.akash.active():
            tag = read_tag(dep.sdl, self.env.installation)
            if tag.owner is Owner.OTHER_INSTALL:
                continue
            assert tag.owner is Owner.THIS_INSTALL, (dep.dseq, tag)
            assert tag.run is not None and str(tag.run) in run_ids
            assert dep.dseq in tracked or str(tag.run) in live_run_ids
        foreign = self.akash.deployments[self.foreign]
        assert foreign.state == "active"


def test_fuzzer_state_machine() -> None:
    run_state_machine_as_test(
        FuzzMachine,
        settings=settings(max_examples=200, stateful_step_count=30, deadline=2000),
    )


class ThreadTransport:
    def __init__(self, inner: FakeAkash) -> None:
        self.inner = inner
        self.local = RequestsTransport()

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
        if url.startswith("http://127.0.0.1:"):
            return self.local.send(
                method,
                url,
                timeout=timeout,
                headers=headers,
                json_body=json_body,
                data=data,
            )
        return self.inner.send(
            method,
            url,
            timeout=timeout,
            headers=headers,
            json_body=json_body,
            data=data,
        )


def thread_env(harness: Harness, said: list[str]) -> WriteEnv:
    return WriteEnv(
        settings=harness.env.settings,
        installation=harness.env.installation,
        clock=harness.clock,
        transport=ThreadTransport(harness.akash),
        api_key=KEY,
        agent_source=harness.env.agent_source,
        say=said.append,
        version="test",
    )


def test_concurrent_uploads_same_path_are_atomic() -> None:
    payloads = [bytes([index]) * (1_300_000 + index) for index in range(4)]
    with Harness() as harness:
        up.start_box(harness.env, box_name("upload"), CPU, harness.env.budget(120))
        root = box_root(harness.akash, harness.env, "upload")
        reader = harness.env.reader()
        try:
            record = reader.live_box(box_name("upload"))
        finally:
            reader.close()
        assert record is not None and record.ready is not None
        assert record.ready.dseq is not None
        deployment = harness.akash.deployments[record.ready.dseq]
        assert deployment.box is not None
        url = deployment.box.url
        token = deployment.box.token
        sources = []
        for index, payload in enumerate(payloads):
            path = harness.root / f"payload-{index}.bin"
            path.write_bytes(payload)
            sources.append(path)
        errors: list[BaseException] = []

        def upload(index: int) -> None:
            client = BoxClient(RequestsTransport(), url, token)
            try:
                client.put(
                    sources[index],
                    rel_remote_path("shared.bin"),
                    harness.env.budget(120),
                )
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=upload, args=(i,)) for i in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        assert errors == []
        final = (root / "shared.bin").read_bytes()
        assert final in payloads
        assert hashlib.sha256(final).hexdigest() in {
            hashlib.sha256(payload).hexdigest() for payload in payloads
        }
        assert not [p for p in root.rglob("*") if "barge-part" in p.name]
        down.down(harness.env, box_name("upload"), harness.env.budget(120))


def test_concurrent_lifecycle_keeps_wal_consistent() -> None:
    with Harness() as harness:
        up.start_box(harness.env, box_name("race"), CPU, harness.env.budget(120))
        errors: list[BaseException] = []
        allowed = (Failure, ProviderUnreachable, AgentError, TransientError)

        def collect(exc: BaseException) -> None:
            if not isinstance(exc, allowed):
                errors.append(exc)

        def starter(env: WriteEnv) -> None:
            try:
                up.start_box(env, box_name("race"), CPU, env.budget(60))
            except BaseException as exc:
                collect(exc)

        def lister(env: WriteEnv) -> None:
            for _ in range(8):
                try:
                    read_boxes.ls(env, env.budget(30))
                except BaseException as exc:
                    collect(exc)

        def jobber(env: WriteEnv) -> None:
            for _ in range(8):
                try:
                    read_remote.jobs(env, None, env.budget(30))
                except BaseException as exc:
                    collect(exc)

        def closer(env: WriteEnv) -> None:
            for _ in range(3):
                try:
                    down.down(env, box_name("race"), env.budget(30))
                except BaseException as exc:
                    collect(exc)

        envs = [thread_env(harness, []) for _ in range(4)]
        barrier = threading.Barrier(4)
        runners = [starter, lister, jobber, closer]

        def run(index: int) -> None:
            barrier.wait(10)
            runners[index](envs[index])

        threads = [threading.Thread(target=run, args=(i,)) for i in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(90)
        assert errors == []

        conn = sqlite3.connect(db_path(harness.env), timeout=10.0)
        try:
            assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
            dangling = conn.execute(
                "SELECT r.run_id FROM runs r JOIN attempts a ON a.run_id = r.run_id "
                "WHERE r.ended IS NOT NULL AND a.phase NOT IN ('closed', 'abandoned')"
            ).fetchall()
            assert dangling == []
            duplicates = conn.execute(
                "SELECT name, COUNT(*) FROM runs WHERE kind = 'box' AND ended IS NULL "
                "GROUP BY name HAVING COUNT(*) > 1"
            ).fetchall()
            assert duplicates == []
        finally:
            conn.close()

        for fault in FAULTS:
            setattr(harness.akash.faults, fault, False)
        for _ in range(3):
            for record in live_box_records(harness.env):
                with contextlib.suppress(Failure):
                    down.down(harness.env, record.name, harness.env.budget(120))
            harness.clock.sleep(TIGHT["orphan_grace_s"] + 1.0)
            with contextlib.suppress(Failure):
                fleet.gc(harness.env, True, harness.env.budget(120))
        assert own_active(harness.akash, harness.env) == []


def test_close_faults_never_report_closed() -> None:
    with Harness() as harness:
        foreign = add_foreign(harness.akash)
        for fault in ("close_stuck", "close_missing"):
            name = f"fault-{fault}"
            record = up.start_box(harness.env, box_name(name), CPU, harness.env.budget(120))
            assert record.ready is not None and record.ready.dseq is not None
            dseq = record.ready.dseq
            setattr(harness.akash.faults, fault, True)
            with pytest.raises(Failure):
                down.down(harness.env, box_name(name), harness.env.budget(120))
            phase = rows(harness.env, "SELECT phase FROM attempts WHERE dseq = ?", (dseq,))[0][
                "phase"
            ]
            assert phase != BoxPhase.CLOSED.value
            if fault == "close_stuck":
                assert dseq in {dep.dseq for dep in own_active(harness.akash, harness.env)}
            setattr(harness.akash.faults, fault, False)
            down.down(harness.env, box_name(name), harness.env.budget(120))
            assert dseq not in {dep.dseq for dep in own_active(harness.akash, harness.env)}
            assert harness.akash.deployments[foreign].state == "active"
        assert harness.akash.deployments[foreign].state == "active"


def test_gc_never_closes_foreign_or_unconfirmed_boxes() -> None:
    with Harness() as harness:
        foreign = add_foreign(harness.akash)
        record = up.start_box(harness.env, box_name("keep"), CPU, harness.env.budget(120))
        assert record.ready is not None and record.ready.dseq is not None
        dseq = record.ready.dseq
        harness.clock.sleep(CPU.hours * 3600 + 121.0)
        harness.akash.faults.close_stuck = True
        with contextlib.suppress(Failure):
            fleet.gc(harness.env, True, harness.env.budget(120))
        phase = rows(harness.env, "SELECT phase FROM attempts WHERE dseq = ?", (dseq,))[0]["phase"]
        assert phase != BoxPhase.CLOSED.value
        assert dseq in {dep.dseq for dep in own_active(harness.akash, harness.env)}
        assert harness.akash.deployments[foreign].state == "active"
        harness.akash.faults.close_stuck = False
        with contextlib.suppress(Failure):
            fleet.gc(harness.env, True, harness.env.budget(120))
        assert own_active(harness.akash, harness.env) == []
        assert harness.akash.deployments[foreign].state == "active"


def test_directory_roundtrip_preserves_bytes() -> None:
    with Harness() as harness:
        up.start_box(harness.env, box_name("tree"), CPU, harness.env.budget(120))
        local = harness.root / "tree-src"
        (local / "sub").mkdir(parents=True)
        (local / "a.txt").write_bytes(b"alpha" * 100)
        (local / "sub" / "b.bin").write_bytes(bytes(range(256)) * 40)
        for path in (local / "a.txt", local / "sub" / "b.bin"):
            relative = path.relative_to(local).as_posix()
            transfer.put(
                harness.env,
                box_name("tree"),
                str(path),
                f"tree/{relative}",
                harness.env.budget(60),
            )
        dest = harness.root / "tree-out"
        gotten = transfer.get(
            harness.env, box_name("tree"), "tree", str(dest), harness.env.budget(60)
        )
        assert gotten.data["files"] == 2
        assert gotten.data["bytes"] == sum(
            (local / rel).stat().st_size for rel in ("a.txt", "sub/b.bin")
        )
        for relative in ("a.txt", "sub/b.bin"):
            source = (local / relative).read_bytes()
            fetched = (dest / relative).read_bytes()
            assert fetched == source
            assert hashlib.sha256(fetched).hexdigest() == hashlib.sha256(source).hexdigest()
        assert not list(dest.parent.glob(f".{dest.name}.barge-get.*"))
        down.down(harness.env, box_name("tree"), harness.env.budget(120))


def test_directory_get_rolls_back_when_one_file_fails() -> None:
    with Harness() as harness:
        up.start_box(harness.env, box_name("rollback"), CPU, harness.env.budget(120))
        root = box_root(harness.akash, harness.env, "rollback")
        (root / "out").mkdir()
        (root / "out" / "a.txt").write_text("alpha")
        (root / "out" / "b.txt").write_text("beta")
        dest = harness.root / "fetched"
        dest.mkdir()
        (dest / "keep.txt").write_text("original")
        attached = attach(harness.env, box_name("rollback"))
        real = attached.client.get_file

        def flaky(remote: Any, size: int, target: Any, budget: Any) -> int:
            if str(remote).endswith("b.txt"):
                raise DownloadFailed("simulated mid download failure")
            return real(remote, size, target, budget)

        with (
            patch.object(attached.client, "get_file", side_effect=flaky),
            pytest.raises(Failure),
        ):
            transfer.get_one(harness.env, attached, "out", str(dest), harness.env.budget(60))
        assert (dest / "keep.txt").read_text() == "original"
        assert sorted(p.name for p in dest.iterdir()) == ["keep.txt"]
        assert not list(dest.parent.glob(f".{dest.name}.barge-get.*"))
        down.down(harness.env, box_name("rollback"), harness.env.budget(120))


def test_symlink_destination_is_rejected(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "secret.txt"
    target.write_text("do not touch")
    link = tmp_path / "link"
    link.symlink_to(outside)
    with pytest.raises(Failure):
        local_target(str(link))
    with pytest.raises(Failure), staged_dir(link, "abc123"):
        pass
    stage = tmp_path / "stage"
    stage.mkdir()
    with pytest.raises(Failure):
        contained(stage, "../escape")


def test_listing_truncation_refuses_partial_directory_get() -> None:
    with Harness() as harness:
        up.start_box(harness.env, box_name("many"), CPU, harness.env.budget(120))
        root = box_root(harness.akash, harness.env, "many")
        many = root / "many"
        many.mkdir()
        for index in range(10_001):
            (many / f"f{index:05d}.txt").touch()
        attached = attach(harness.env, box_name("many"))
        listing = attached.client.listing(rel_remote_path("many"), harness.env.budget(120))
        assert listing.truncated is True
        assert listing.total == 10_001
        assert len(listing.entries) == 10_000
        files = read_remote.files(harness.env, box_name("many"), "many", harness.env.budget(120))
        assert files.data["truncated"] is True
        dest = harness.root / "many-out"
        dest.mkdir()
        (dest / "keep.txt").write_text("original")
        with pytest.raises(Failure):
            transfer.get(harness.env, box_name("many"), "many", str(dest), harness.env.budget(120))
        assert sorted(p.name for p in dest.iterdir()) == ["keep.txt"]
        assert not list(dest.parent.glob(f".{dest.name}.barge-get.*"))
        down.down(harness.env, box_name("many"), harness.env.budget(120))


def test_path_escape_payloads_never_leave_the_box() -> None:
    with Harness() as harness:
        up.start_box(harness.env, box_name("escape"), CPU, harness.env.budget(120))
        root = box_root(harness.akash, harness.env, "escape")
        local = harness.root / "payload.bin"
        local.write_bytes(b"contained")
        for remote in ("../escape", "a/../b", "/w/../etc/passwd", "..", "a//b"):
            with pytest.raises(Failure):
                transfer.put(
                    harness.env, box_name("escape"), str(local), remote, harness.env.budget(60)
                )
        assert not (root.parent / "escape").exists()
        transfer.put(
            harness.env,
            box_name("escape"),
            str(local),
            "/etc/passwd",
            harness.env.budget(60),
        )
        target = (root / "etc" / "passwd").resolve()
        assert target.is_file() and root.resolve() in target.parents
        assert target.read_bytes() == b"contained"
        down.down(harness.env, box_name("escape"), harness.env.budget(120))
