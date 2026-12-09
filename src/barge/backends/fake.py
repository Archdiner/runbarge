from __future__ import annotations

import atexit
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import requests

from .base import (
    BoxSpec,
    BoxStatus,
    Handle,
    Offer,
    OnEvent,
    OwnedDeployment,
    Phase,
    Progress,
    ShouldStop,
)

AGENT = Path(__file__).resolve().parents[1] / "box" / "agent.py"


def _free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class FakeBackend:
    name = "fake"

    def __init__(self, root: str | None = None):
        self.root = root or tempfile.mkdtemp(prefix="barge-fake-")
        self.procs: dict[str, subprocess.Popen] = {}
        self.ports: dict[str, int] = {}
        atexit.register(self._kill_all)

    def _kill_all(self) -> None:
        for proc in self.procs.values():
            if proc.poll() is None:
                proc.kill()

    def quote(self, spec: BoxSpec) -> list[Offer]:
        spec.validate()
        return [
            Offer(
                provider="local",
                gpu_model="cpu" if not spec.gpus else spec.gpu_models[0],
                usd_hr=0.0,
            )
        ]

    def create(
        self,
        spec: BoxSpec,
        offer: Offer | None = None,
        on_event: OnEvent | None = None,
        should_stop: ShouldStop | None = None,
    ) -> Handle:
        spec.validate()
        token = secrets.token_hex(16)
        port = _free_port()
        name = spec.name or ("fake-" + secrets.token_hex(4))
        env = {
            **os.environ,
            "BOX_ROOT": self.root,
            "BOX_TOKEN": token,
            "BOX_PORT": str(port),
            **({"BOX_SETUP": spec.setup} if spec.setup else {}),
        }
        proc = subprocess.Popen(
            [sys.executable, str(AGENT)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        self.procs[name] = proc
        self.ports[name] = port
        if on_event is not None:
            on_event(Progress(Phase.BIDDING, dseq=name))
        url = f"http://127.0.0.1:{port}"
        deadline = time.time() + 20
        while time.time() < deadline:
            if proc.poll() is not None:
                out = (proc.stdout.read() or b"").decode("utf-8", "replace")
                raise RuntimeError(f"fake box exited:\n{out}")
            try:
                resp = requests.get(url + "/health", headers={"X-Box-Token": token}, timeout=2)
                if resp.status_code == 200:
                    return Handle(
                        name=name,
                        backend=self.name,
                        dseq=name,
                        provider="local",
                        url=url,
                        token=token,
                        usd_hr=0.0,
                        created=time.time(),
                        hours=spec.hours,
                        gpu="cpu" if not spec.gpus else spec.gpu_models[0],
                        persist=self.root,
                        boot_id=resp.json().get("boot_id"),
                        run_id=spec.run_id,
                    )
            except requests.RequestException:
                pass
            time.sleep(0.1)
        raise RuntimeError("fake box did not become ready")

    def status(self, h: Handle) -> BoxStatus:
        health = requests.get(h.url + "/health", headers={"X-Box-Token": h.token}, timeout=5).json()
        return BoxStatus(
            state="active",
            url=h.url,
            usd_hr=0.0,
            spent_usd=0.0,
            age_h=round(max(0.0, time.time() - h.created) / 3600, 3),
            restarts=max(0, int(health.get("boots", 1)) - 1),
            boot_id=health.get("boot_id"),
        )

    def close(self, owned: OwnedDeployment) -> None:
        proc = self.procs.pop(owned.dseq, None)
        self.ports.pop(owned.dseq, None)
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        if proc and proc.stdout:
            proc.stdout.close()

    def funding(self) -> str | None:
        return None

    def deployment_state(self, dseq: str) -> str:
        proc = self.procs.get(dseq)
        return "active" if proc is not None and proc.poll() is None else "closed"

    def list_active(self) -> list[Handle]:
        return [
            Handle(
                name=name,
                backend=self.name,
                dseq=name,
                provider="local",
                url=f"http://127.0.0.1:{self.ports[name]}",
                token="",
                usd_hr=0.0,
                created=0.0,
                hours=0.0,
                gpu="cpu",
            )
            for name, proc in self.procs.items()
            if proc.poll() is None
        ]

    def reconcile(
        self,
        installation_id: str,
        owned_run_ids: set[str],
        orphans: set[str],
        apply: bool = True,
    ) -> dict[str, list[str]]:
        return {"closed": [], "orphans": [], "foreign": []}
