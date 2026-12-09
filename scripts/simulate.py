from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import random
import re
import tempfile
from collections.abc import Mapping
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from barge.akash.console import API
from barge.akash.ops import TransientError
from barge.akash.transport import Response
from barge.kernel.ids import box_name
from barge.kernel.outcome import CloseUnconfirmed, StartFailed
from barge.kernel.settings import Settings
from barge.kernel.spec import BoxSpec
from barge.store.open import open_store
from barge.workflows.env import WriteEnv
from barge.workflows.write.down import down
from barge.workflows.write.lifecycle import reconcile
from barge.workflows.write.up import start_box

KEY = "sim-key"
ENV_LINE = re.compile(r"^(\s+- [A-Z_]+=)(.*)$", re.MULTILINE)


class SimClock:
    def __init__(self, start: float = 1_800_000_000.0) -> None:
        self.t = start

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        if seconds > 0:
            self.t += seconds


@dataclass
class SimDeployment:
    dseq: str
    sdl: str
    state: str = "active"
    provider: str = ""
    lease_state: str = ""
    url: str = ""

    @property
    def redacted(self) -> str:
        return ENV_LINE.sub(lambda m: m.group(1) + "ac-secret://redacted", self.sdl)


@dataclass
class SimAkash:
    clock: SimClock
    post_ambiguous: bool = False
    fail_close: bool = False
    close_missing: bool = False
    deployments: dict[str, SimDeployment] = field(default_factory=dict)
    next_dseq: int = 1000

    def add_foreign(self, tag_placement: str) -> str:
        self.next_dseq += 1
        which = str(self.next_dseq)
        sdl = (
            'version: "2.0"\n'
            "services:\n  box:\n    env:\n      - BARGE_RUN_ID=ac-secret://x\n"
            f"profiles:\n  placement:\n    {tag_placement}:\n      pricing: {{}}\n"
        )
        self.deployments[which] = SimDeployment(which, sdl)
        return which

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
        if url.startswith("http://127.0.0.1:8000"):
            if url.endswith("/health"):
                return self._json(200, {"agent": "barge", "boot_id": "boot-1", "boots": 1})
            return self._json(404, {"agent": "barge", "error": "not found"})
        if not url.startswith(API):
            return Response(503, b"no network")
        parsed = urlparse(url[len(API) :])
        query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        route = parsed.path
        if method == "POST" and route == "/deployments":
            limit = json_body["data"]["runtimeLimitHours"]
            if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
                return self._json(400, {"message": "runtimeLimitHours must be an integer"})
            self.next_dseq += 1
            which = str(self.next_dseq)
            self.deployments[which] = SimDeployment(which, json_body["data"]["sdl"])
            if self.post_ambiguous:
                self.post_ambiguous = False
                raise TransientError(0, "read timed out after POST")
            return self._json(200, {"data": {"dseq": which}})
        if method == "GET" and route == "/bids":
            which = query.get("dseq", "")
            dep = self.deployments.get(which)
            if dep is None or dep.state != "active":
                return self._json(200, {"data": []})
            bid = {
                "bid": {
                    "id": {"provider": "akash1simprovider", "dseq": which, "gseq": 1, "oseq": 1},
                    "state": "open",
                    "price": {"amount": "40"},
                    "resources_offer": [],
                }
            }
            return self._json(200, {"data": [bid]})
        if method == "POST" and route == "/leases":
            lease = json_body["leases"][0]
            dep = self.deployments[str(lease["dseq"])]
            dep.provider = str(lease["provider"])
            dep.lease_state = "active"
            dep.url = "http://127.0.0.1:8000"
            return self._json(200, {"data": {}})
        if route.startswith("/deployments/"):
            which = route.rsplit("/", 1)[1]
            dep = self.deployments.get(which)
            if method == "DELETE":
                if dep is not None and not self.fail_close:
                    dep.state = "closed"
                    dep.lease_state = "closed" if dep.provider else ""
                return self._json(200 if dep else 404, {})
            if dep is None or (self.close_missing and dep.state == "closed"):
                return self._json(404, {"message": "not found"})
            return self._json(200, {"data": self._view(dep)})
        if method == "GET" and route == "/deployments":
            items = [self._view(d) for d in self.deployments.values() if d.state == "active"]
            return self._json(
                200, {"data": {"deployments": items, "pagination": {"hasMore": False}}}
            )
        if route == "/blocks":
            now = self.clock.now()
            rows = [
                {"datetime": dt.datetime.fromtimestamp(now - i * 6.0, dt.UTC).isoformat()}
                for i in range(10)
            ]
            return self._json(200, rows)
        if route == "/balances":
            return self._json(200, {"data": {"total": 25_000_000}})
        if route == "/user/me":
            return self._json(200, {"data": {"id": "sim"}})
        if route == "/wallets":
            return self._json(200, {"data": [{"isTrialing": False}]})
        return self._json(404, {"message": f"no route {method} {route}"})

    def _view(self, dep: SimDeployment) -> dict[str, Any]:
        leases = []
        if dep.provider:
            services = (
                {"box": {"uris": [dep.url], "available_replicas": 1}}
                if dep.lease_state == "active"
                else {}
            )
            leases.append(
                {
                    "id": {"provider": dep.provider, "dseq": dep.dseq},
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

    def _json(self, status: int, body: Any) -> Response:
        return Response(status, json.dumps(body).encode(), {"content-type": "application/json"})


def one(seed: int, settings: Settings, installation: Any) -> None:
    rng = random.Random(seed)
    clock = SimClock()
    sim = SimAkash(
        clock=clock,
        post_ambiguous=rng.random() < 0.35,
        fail_close=rng.random() < 0.25,
        close_missing=rng.random() < 0.15,
        next_dseq=1000 + seed * 10,
    )
    foreign_ids: set[str] = set()
    if rng.random() < 0.25:
        foreign_ids.add(sim.add_foreign("dcloud-0000000000000001-aaaaaaaaaaaaaaaa"))
    if rng.random() < 0.15:
        foreign_ids.add(sim.add_foreign("dcloud"))
    env = WriteEnv(
        settings=settings,
        installation=installation,
        clock=clock,
        transport=sim,
        api_key=KEY,
        agent_source=b"# sim agent\n",
        say=lambda _: None,
        version="sim",
    )
    spec = BoxSpec(gpus=0, cpu=1, mem="1Gi", disk="2Gi", hours=1, max_usd_hr=0.05, retries=0)
    name = box_name(f"b{seed}")
    try:
        start_box(env, name, spec, env.budget(600))
    except (StartFailed, CloseUnconfirmed):
        sim.fail_close = False
        sim.close_missing = False
        reconcile(env, env.budget(600), apply_changes=True)
    else:
        try:
            down(env, name, env.budget(600))
        except CloseUnconfirmed:
            sim.fail_close = False
            sim.close_missing = False
            reconcile(env, env.budget(600), apply_changes=True)
            down(env, name, env.budget(600))

    reader = env.reader()
    try:
        open_live = reader.live_runs()
    finally:
        reader.close()
    assert open_live == [], (seed, open_live)
    for dseq, dep in sim.deployments.items():
        if dseq in foreign_ids:
            assert dep.state == "active", (seed, dseq, dep)
        else:
            assert dep.state == "closed", (seed, dseq, dep)


def _run_shard(seeds: list[int]) -> None:
    with tempfile.TemporaryDirectory() as root:
        settings = Settings(
            state_dir=Path(root) / "state",
            bid_wait_s=1.0,
            bid_poll_s=0.5,
            poll_s=0.5,
            close_verify_s=6.0,
            orphan_grace_s=0.0,
            start_timeout_min=1.0,
            gpu_start_timeout_min=1.0,
        )
        opened = open_store(settings.state_dir)
        for seed in seeds:
            one(seed, settings, opened.installation)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--seeds", type=int, default=2000)
    args = parser.parse_args()
    workers = min(4, os.cpu_count() or 1)
    seeds = list(range(args.seeds))
    shards = [seeds[i::workers] for i in range(workers)]
    with ProcessPoolExecutor(max_workers=workers) as pool:
        list(pool.map(_run_shard, shards))
    print(f"{args.seeds} seeds ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
