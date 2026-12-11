from __future__ import annotations

import atexit
import contextlib
import datetime as dt
import json
import os
import re
import shutil
import signal
import tempfile
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from barge.akash.console import API
from barge.akash.ops import TransientError
from barge.akash.transport import RequestsTransport, Response
from barge.kernel.settings import Settings
from barge.remote.agent import Agent
from barge.store.open import open_store
from barge.surfaces.bootstrap import agent_source
from barge.workflows.env import WriteEnv

KEY = "test-key-never-real"
ENV_LINE = re.compile(r"^(\s+- [A-Z_]+=)(.*)$", re.MULTILINE)
BLOCK_S = 6.0


class FakeClock:
    def __init__(self, start: float = 1_800_000_000.0, real_fraction: float = 0.002) -> None:
        self.t = start
        self.real_fraction = real_fraction
        self.lock = threading.Lock()

    def now(self) -> float:
        with self.lock:
            return self.t

    def sleep(self, seconds: float) -> None:
        if seconds <= 0:
            return
        time.sleep(min(seconds * self.real_fraction, 0.05))
        with self.lock:
            self.t += seconds


@dataclass
class Provider:
    address: str
    gpu: str = "rtx4090"
    uact: float = 60.0


@dataclass
class Faults:
    post_ambiguous: bool = False
    post_reject: int = 0
    no_bids: bool = False
    close_stuck: bool = False
    close_missing: bool = False
    provider_404: bool = False
    provider_timeout: bool = False
    console_down: bool = False
    silent_agent: bool = False
    no_uri_providers: set[str] = field(default_factory=set)
    wallet_trial: bool = False
    trial_gpu_model: str = ""
    spend_by_dseq: dict[str, float] = field(default_factory=dict)
    spend_by_day: dict[str, float] = field(default_factory=dict)


@dataclass
class Box:
    root: Path
    runtime: Path
    token: str
    run: str
    setup: str = ""
    agent: Agent | None = None
    server: Any = None
    port: int = 0
    _registered: bool = False

    def start(self, fresh_boot: bool) -> None:
        if fresh_boot and self.runtime.exists():
            shutil.rmtree(self.runtime)
        self.agent = Agent(
            str(self.root), self.token, str(self.runtime), setup=self.setup, box_id=self.run
        )
        self.server = self.agent.server(0, "127.0.0.1")
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        if not self._registered:
            atexit.register(self._cleanup)
            self._registered = True

    def _cleanup(self) -> None:
        self.stop()
        self.kill_jobs()

    def kill_jobs(self) -> None:
        jobs_dir = self.root / "jobs"
        if not jobs_dir.is_dir():
            return
        for meta in jobs_dir.glob("*.json"):
            with contextlib.suppress(OSError, ValueError):
                pid = json.loads(meta.read_text()).get("pid")
                if pid:
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.killpg(int(pid), signal.SIGKILL)

    def stop(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


@dataclass
class Deployment:
    dseq: str
    sdl: str
    state: str = "active"
    created: float = 0.0
    provider: Provider | None = None
    lease_state: str = ""
    box: Box | None = None
    closed_at: float | None = None

    @property
    def redacted(self) -> str:
        return ENV_LINE.sub(lambda m: m.group(1) + "ac-secret://redacted", self.sdl)

    def env_value(self, key: str) -> str:
        match = re.search(rf"- {key}=(\S+)", self.sdl)
        if match:
            return match.group(1)
        quoted = re.search(rf'- "({key}=.*)"', self.sdl)
        if quoted:
            raw = json.loads(f'"{quoted.group(1)}"')
            return str(raw).split("=", 1)[1]
        return ""


@dataclass
class FakeAkash:
    clock: FakeClock
    workdir: Path
    providers: list[Provider] = field(
        default_factory=lambda: [
            Provider("akash1provideraaaaaaaa"),
            Provider("akash1providerbbbbbbbb", uact=80.0),
        ]
    )
    faults: Faults = field(default_factory=Faults)
    deployments: dict[str, Deployment] = field(default_factory=dict)
    next_dseq: int = 24_000_000
    calls: list[tuple[str, str]] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)
    real: RequestsTransport = field(default_factory=RequestsTransport)

    def send(
        self,
        method: str,
        url: str,
        *,
        timeout: float,
        headers: Mapping[str, str] | None = None,
        json_body: Any = None,
        data: bytes | None = None,
    ) -> Response:
        if url.startswith(API):
            if self.faults.console_down:
                raise TransientError(0, "connection refused")
            if (headers or {}).get("x-api-key") != KEY:
                return self._json(401, {"message": "bad key"})
            with self.lock:
                self.calls.append((method, url[len(API) :]))
                return self._console(method, url[len(API) :], json_body)
        if not url.startswith("http://127.0.0.1:"):
            self.calls.append((method, url))
            return Response(503, b"no network in tests")
        if self.faults.provider_timeout:
            raise TransientError(0, "read timed out")
        if self.faults.provider_404:
            return Response(404, b"<html><body>404 page not found</body></html>")
        return self.real.send(
            method, url, timeout=min(timeout, 10.0), headers=headers, json_body=json_body, data=data
        )

    def _json(self, status: int, body: Any) -> Response:
        return Response(status, json.dumps(body).encode(), {"content-type": "application/json"})

    def _view(self, dep: Deployment) -> dict[str, Any]:
        leases = []
        if dep.provider is not None:
            services: dict[str, Any] = {}
            if (
                dep.lease_state == "active"
                and dep.provider.address not in self.faults.no_uri_providers
            ):
                if dep.box is not None and dep.box.server is not None:
                    services = {"box": {"uris": [dep.box.url], "available_replicas": 1}}
                elif self.faults.silent_agent:
                    services = {"box": {"uris": ["http://127.0.0.1:1"], "available_replicas": 1}}
            leases.append(
                {
                    "id": {"provider": dep.provider.address, "dseq": dep.dseq},
                    "state": dep.lease_state,
                    "status": {"services": services},
                }
            )
        return {
            "deployment": {"id": {"dseq": dep.dseq}, "state": dep.state},
            "leases": leases,
            "consoleSettings": {"sdl": dep.redacted},
            "escrow_account": {"state": {"transferred": []}},
        }

    def _console(self, method: str, path: str, body: Any) -> Response:
        parsed = urlparse(path)
        query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        route = parsed.path
        if method == "POST" and route == "/deployments":
            if self.faults.post_reject:
                return self._json(self.faults.post_reject, {"message": "rejected"})
            limit = body["data"]["runtimeLimitHours"]
            if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
                return self._json(400, {"message": "runtimeLimitHours must be a positive integer"})
            self.next_dseq += 1
            which = str(self.next_dseq)
            self.deployments[which] = Deployment(
                which, body["data"]["sdl"], created=self.clock.now()
            )
            if self.faults.post_ambiguous:
                raise TransientError(0, "read timed out after the deployment was created")
            return self._json(200, {"data": {"dseq": which}})
        if method == "GET" and route == "/bids":
            dep = self.deployments.get(query.get("dseq", ""))
            if dep is None or dep.state != "active" or self.faults.no_bids:
                return self._json(200, {"data": []})
            return self._json(200, {"data": [self._bid(dep.dseq, p) for p in self.providers]})
        if method == "POST" and route == "/leases":
            lease = body["leases"][0]
            dep = self.deployments.get(str(lease["dseq"]))
            if dep is None or dep.state != "active":
                return self._json(400, {"message": "deployment closed"})
            dep.provider = next(p for p in self.providers if p.address == lease["provider"])
            dep.lease_state = "active"
            if (
                not self.faults.silent_agent
                and dep.provider.address not in self.faults.no_uri_providers
            ):
                root = Path(tempfile.mkdtemp(dir=self.workdir, prefix=f"box-{dep.dseq}-"))
                dep.box = Box(
                    root / "w",
                    root / "runtime",
                    dep.env_value("BOX_TOKEN"),
                    dep.env_value("BARGE_RUN_ID"),
                    setup="" if dep.env_value("BOX_SETUP_DEFER") else dep.env_value("BOX_SETUP"),
                )
                dep.box.start(fresh_boot=True)
            return self._json(200, {"data": {}})
        if route.startswith("/deployments/"):
            which = route.rsplit("/", 1)[1]
            dep = self.deployments.get(which)
            if method == "DELETE":
                if dep is not None and not self.faults.close_stuck:
                    self._close(dep)
                return self._json(200 if dep else 404, {})
            if dep is None or (self.faults.close_missing and dep.state == "closed"):
                return self._json(404, {"message": "not found"})
            return self._json(200, {"data": self._view(dep)})
        if method == "GET" and route == "/deployments":
            items = [self._view(d) for d in self.deployments.values() if d.state == "active"]
            return self._json(
                200, {"data": {"deployments": items, "pagination": {"hasMore": False}}}
            )
        if route == "/blocks":
            now = self.clock.now()
            n = int(query.get("limit", "30"))
            stamps = [
                {"datetime": dt.datetime.fromtimestamp(now - i * BLOCK_S, dt.UTC).isoformat()}
                for i in range(n)
            ]
            return self._json(200, stamps)
        if route == "/balances":
            return self._json(200, {"data": {"total": 25_000_000}})
        if route == "/user/me":
            return self._json(200, {"data": {"id": "user-1"}})
        if route == "/wallets":
            return self._json(200, {"data": [{"isTrialing": self.faults.wallet_trial}]})
        if route == "/gpu":
            models = sorted({p.gpu for p in self.providers})
            return self._json(
                200, {"gpus": {"details": {"nvidia": [{"model": m} for m in models]}}}
            )
        if route == "/gpu-prices":
            models = [
                {
                    "vendor": "nvidia",
                    "model": p.gpu,
                    "ram": "40Gi",
                    "availability": {"total": 2, "available": 2},
                    "price": {
                        "min": round(p.uact * 3600 / BLOCK_S / 1_000_000, 4),
                        "avg": round(p.uact * 3600 / BLOCK_S / 1_000_000, 4),
                    },
                }
                for p in self.providers
            ]
            return self._json(200, {"models": models})
        if route == "/providers":
            return self._json(
                200,
                [
                    {
                        "owner": p.address,
                        "isOnline": True,
                        "featPersistentStorage": True,
                        "gpuModels": [{"vendor": "nvidia", "model": p.gpu, "ram": "40Gi"}],
                        "stats": {
                            "gpu": {"available": 2},
                            "cpu": {"available": 16000},
                            "memory": {"available": 64 * 1024**3},
                            "storage": {
                                "ephemeral": {"available": 120 * 1024**3},
                                "persistent": {"available": 100 * 1024**3},
                            },
                        },
                    }
                    for p in self.providers
                ],
            )
        if route == "/deployment-spend":
            deps = [{"dseq": d, "consumedUsd": amt} for d, amt in self.faults.spend_by_dseq.items()]
            days = [{"date": d, "consumedUsd": amt} for d, amt in self.faults.spend_by_day.items()]
            return self._json(200, {"data": {"deployments": deps, "days": days}})
        if route == "/trial-gpu-availability":
            items = (
                [{"model": self.faults.trial_gpu_model, "freeUnits": 1}]
                if self.faults.trial_gpu_model
                else []
            )
            return self._json(200, {"data": items})
        return self._json(404, {"message": f"no route {method} {route}"})

    def _bid(self, which: str, provider: Provider) -> dict[str, Any]:
        return {
            "bid": {
                "id": {"provider": provider.address, "dseq": which, "gseq": 1, "oseq": 1},
                "state": "open",
                "price": {"amount": str(provider.uact)},
                "resources_offer": [
                    {
                        "resources": {
                            "gpu": {"attributes": [{"key": f"vendor/nvidia/model/{provider.gpu}"}]}
                        }
                    }
                ],
            }
        }

    def _close(self, dep: Deployment) -> None:
        dep.state = "closed"
        dep.lease_state = "closed" if dep.provider else ""
        dep.closed_at = self.clock.now()
        if dep.box is not None:
            dep.box.stop()

    def restart_container(self, which: str) -> None:
        box = self.deployments[which].box
        assert box is not None
        box.stop()
        box.kill_jobs()
        box.start(fresh_boot=True)

    def restart_agent_only(self, which: str) -> None:
        box = self.deployments[which].box
        assert box is not None
        box.stop()
        box.start(fresh_boot=False)

    def active(self) -> list[Deployment]:
        return [d for d in self.deployments.values() if d.state == "active"]

    def shutdown(self) -> None:
        for dep in self.deployments.values():
            if dep.box is not None:
                dep.box.stop()
                dep.box.kill_jobs()


FAST = {
    "bid_wait_s": 20.0,
    "bid_poll_s": 4.0,
    "poll_s": 2.0,
    "close_verify_s": 30.0,
    "agent_grace_s": 60.0,
    "orphan_grace_s": 120.0,
    "start_timeout_min": 5.0,
    "gpu_start_timeout_min": 5.0,
}


@dataclass
class World:
    env: WriteEnv
    akash: FakeAkash
    clock: FakeClock
    root: Path
    said: list[str]


def make_env(
    root: Path, akash: FakeAkash, clock: FakeClock, said: list[str], **overrides: Any
) -> WriteEnv:
    settings = Settings(state_dir=root / "state", **{**FAST, **overrides})
    opened = open_store(settings.state_dir)
    return WriteEnv(
        settings=settings,
        installation=opened.installation,
        clock=clock,
        transport=akash,
        api_key=KEY,
        agent_source=agent_source(),
        say=said.append,
        version="test",
    )


@contextmanager
def world(**overrides: Any) -> Iterator[World]:
    tmp = Path(tempfile.mkdtemp(prefix="barge-world-"))
    clock = FakeClock()
    akash = FakeAkash(clock, tmp)
    said: list[str] = []
    try:
        yield World(make_env(tmp, akash, clock, said, **overrides), akash, clock, tmp, said)
    finally:
        akash.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)
