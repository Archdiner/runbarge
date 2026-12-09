"""Shared helpers for the stdlib test suite."""

from __future__ import annotations

import atexit
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import requests  # noqa: E402

import barge  # noqa: E402
from barge.box.client import BoxClient  # noqa: E402

AGENT = Path(barge.__file__).resolve().parent / "box" / "agent.py"


def free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class AgentProcess:
    def __init__(self, root: str, token: str = "secret"):
        self.root = root
        self.token = token
        self.port = free_port()
        self.proc: subprocess.Popen | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> None:
        env = {
            **os.environ,
            "BOX_ROOT": self.root,
            "BOX_TOKEN": self.token,
            "BOX_PORT": str(self.port),
        }
        self.proc = subprocess.Popen(
            [sys.executable, str(AGENT)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        atexit.register(self.stop)

    def wait_ready(self, timeout: float = 15) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.proc and self.proc.poll() is not None:
                out = (self.proc.stdout.read() or b"").decode("utf-8", "replace")
                raise RuntimeError(f"agent exited early:\n{out}")
            try:
                resp = requests.get(
                    self.url + "/health",
                    headers={"X-Box-Token": self.token},
                    timeout=2,
                )
                if resp.status_code == 200:
                    return
            except requests.RequestException:
                pass
            time.sleep(0.1)
        raise RuntimeError("agent did not become ready")

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        if self.proc and self.proc.stdout:
            self.proc.stdout.close()
        self.proc = None

    def client(self, token: str | None = None) -> BoxClient:
        return BoxClient(self.url, token or self.token)
