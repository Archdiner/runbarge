from __future__ import annotations

import hashlib
import json
import secrets
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

from ..akash.ops import DefinitiveError, IdempotentOp, MutatingOp, TransientError, once, retry
from ..akash.transport import Response, Transport
from ..kernel.budget import ExecutionBudget
from ..kernel.ids import JobName, RelRemotePath
from ..kernel.outcome import DeadlineExceeded, DownloadFailed, InvalidInput
from ..kernel.state import ProviderObs
from .staging import ContainedLocalPath, download, sha256_file

CHUNK = 1_000_000
DOWNLOAD_STEP = 8_000_000
PARALLEL = 8
LS_LIMIT = 10000


class AgentError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"box agent HTTP {status}: {message}")
        self.status = status
        self.message = message


class ProviderUnreachable(Exception):
    def __init__(self, obs: ProviderObs, detail: str) -> None:
        super().__init__(detail)
        self.obs = obs
        self.detail = detail


@dataclass(frozen=True)
class Listing:
    entries: tuple[tuple[str, int], ...]
    total: int
    truncated: bool


@dataclass(frozen=True)
class Health:
    boot_id: str
    boots: int
    uptime: float
    box_id: str
    gpu: str | None
    setup: dict[str, Any] | None
    setup_done: bool = False


def _from_agent(resp: Response) -> dict[str, Any] | None:
    data = resp.json()
    if isinstance(data, dict) and data.get("agent") == "barge":
        return data
    return None


class BoxClient:
    def __init__(self, transport: Transport, url: str, token: str) -> None:
        self.transport = transport
        self.url = url.rstrip("/")
        self.token = token

    def _send(
        self, method: str, path: str, timeout: float, body: Any = None, data: bytes | None = None
    ) -> Response:
        headers = {"X-Box-Token": self.token}
        if body is not None:
            headers["Content-Type"] = "application/json"
        try:
            resp = self.transport.send(
                method, self.url + path, timeout=timeout, headers=headers, json_body=body, data=data
            )
        except TransientError as exc:
            raise TransientError(0, f"box unreachable: {exc.message}") from None
        if resp.status < 400:
            return resp
        agent = _from_agent(resp)
        if agent is None:
            if resp.status in (502, 503, 504, 429) or resp.status >= 500:
                raise TransientError(resp.status, "provider ingress did not reach the agent")
            raise ProviderUnreachable(
                ProviderObs.HTTP404 if resp.status == 404 else ProviderObs.TIMEOUT,
                f"provider answered {resp.status} without the barge agent behind it",
            )
        raise AgentError(resp.status, str(agent.get("error") or resp.text()))

    def _json(self, method: str, path: str, body: Any = None) -> Any:
        def call(timeout: float) -> Any:
            return self._send(method, path, timeout, body).json()

        return call

    def _read(self, name: str, path: str, budget: ExecutionBudget) -> dict[str, Any]:
        try:
            data = retry(IdempotentOp(name, self._json("GET", path)), budget)
        except DeadlineExceeded as exc:
            raise ProviderUnreachable(ProviderObs.TIMEOUT, str(exc)) from None
        if not isinstance(data, dict):
            raise AgentError(200, f"{name} answered with a non-object")
        return data

    def _write(self, name: str, path: str, body: Any, budget: ExecutionBudget) -> dict[str, Any]:
        try:
            data = retry(IdempotentOp(name, self._json("POST", path, body)), budget)
        except DeadlineExceeded as exc:
            raise ProviderUnreachable(ProviderObs.TIMEOUT, str(exc)) from None
        if not isinstance(data, dict):
            raise AgentError(200, f"{name} answered with a non-object")
        return data

    def health(self, budget: ExecutionBudget) -> Health:
        data = self._read("health", "/health", budget)
        boot = str(data.get("boot_id") or "")
        if not boot:
            raise AgentError(200, "health answered without a boot_id")
        return Health(
            boot_id=boot,
            boots=int(data.get("boots") or 1),
            uptime=float(data.get("uptime") or 0),
            box_id=str(data.get("box_id") or ""),
            gpu=data.get("gpu"),
            setup=data.get("setup") if isinstance(data.get("setup"), dict) else None,
            setup_done=bool(data.get("setup_done")),
        )

    def probe(self, timeout: float) -> Health | None:
        try:
            resp = self._send("GET", "/health", timeout)
        except (TransientError, ProviderUnreachable, AgentError, DefinitiveError):
            return None
        data = _from_agent(resp)
        if data is None or not data.get("boot_id"):
            return None
        return Health(
            boot_id=str(data["boot_id"]),
            boots=int(data.get("boots") or 1),
            uptime=float(data.get("uptime") or 0),
            box_id=str(data.get("box_id") or ""),
            gpu=data.get("gpu"),
            setup=data.get("setup") if isinstance(data.get("setup"), dict) else None,
            setup_done=bool(data.get("setup_done")),
        )

    def stat(self, remote: RelRemotePath, budget: ExecutionBudget) -> dict[str, Any] | None:
        try:
            return self._read("stat", f"/stat/{quote(remote)}", budget)
        except AgentError as exc:
            if exc.status == 404:
                return None
            raise

    def sha(self, remote: RelRemotePath, budget: ExecutionBudget) -> str:
        return str(self._read("sha", f"/sha/{quote(remote)}", budget)["sha256"])

    def listing(
        self, remote: RelRemotePath, budget: ExecutionBudget, limit: int = LS_LIMIT
    ) -> Listing:
        data = self._read("ls", f"/ls/{quote(remote)}?{urlencode({'limit': limit})}", budget)
        entries = tuple(
            (str(e["path"]), int(e["size"]))
            for e in data.get("entries") or []
            if isinstance(e, dict)
        )
        return Listing(entries, int(data.get("total") or 0), bool(data.get("truncated")))

    def job(
        self, name: JobName, budget: ExecutionBudget, tail: int = 4000
    ) -> dict[str, Any] | None:
        try:
            return self._read("job", f"/job/{quote(name)}?{urlencode({'tail': tail})}", budget)
        except AgentError as exc:
            if exc.status == 404:
                return None
            raise

    def jobs(self, budget: ExecutionBudget) -> dict[str, dict[str, Any]]:
        data = self._read("jobs", "/jobs", budget).get("jobs") or {}
        return {str(k): v for k, v in data.items() if isinstance(v, dict)}

    def run(
        self, name: JobName, cmd: str, resume: bool, key: str, budget: ExecutionBudget
    ) -> dict[str, Any]:
        return self._write(
            "run", "/run", {"name": name, "cmd": cmd, "resume": resume, "key": key}, budget
        )

    def kill(self, name: JobName, budget: ExecutionBudget) -> dict[str, Any]:
        return self._write("kill", f"/kill/{quote(name)}", {}, budget)

    def rm(self, remote: RelRemotePath, budget: ExecutionBudget) -> dict[str, Any]:
        return self._write("rm", f"/rm/{quote(remote)}", {}, budget)

    def sh(self, cmd: str, timeout_s: float, budget: ExecutionBudget) -> dict[str, Any]:
        def call(timeout: float) -> Any:
            return self._send(
                "POST", "/sh", max(timeout, timeout_s + 20), {"cmd": cmd, "timeout": timeout_s}
            ).json()

        try:
            data = once(MutatingOp("sh", call), budget)
        except (TransientError, DeadlineExceeded) as exc:
            raise ProviderUnreachable(ProviderObs.TIMEOUT, f"box did not answer: {exc}") from None
        if not isinstance(data, dict):
            raise AgentError(200, "sh answered with a non-object")
        return data

    def put(self, local: Path, remote: RelRemotePath, budget: ExecutionBudget) -> int:
        if not local.is_file():
            raise InvalidInput(f"{local} is not a file")
        size = local.stat().st_size
        upload = secrets.token_hex(16)
        digest = sha256_file(local)

        def chunk(offset: int) -> None:
            with local.open("rb") as fh:
                fh.seek(offset)
                data = fh.read(CHUNK)
            query = urlencode({"upload": upload, "offset": offset, "total": size})

            def call(timeout: float) -> None:
                self._send("PUT", f"/f/{quote(remote)}?{query}", timeout, data=data)

            retry(IdempotentOp(f"put {remote}@{offset}", call), budget)

        with ThreadPoolExecutor(PARALLEL) as pool:
            try:
                list(pool.map(chunk, list(range(0, size, CHUNK)) or [0]))
            except (DeadlineExceeded, TransientError) as exc:
                raise ProviderUnreachable(
                    ProviderObs.TIMEOUT, f"box did not answer during upload: {exc}"
                ) from None
        self._write("commit", "/commit", {"path": remote, "upload": upload, "sha": digest}, budget)
        return size

    def get_file(
        self, remote: RelRemotePath, size: int, target: ContainedLocalPath, budget: ExecutionBudget
    ) -> int:
        want = self.sha(remote, budget)

        def fetch(offset: int, n: int) -> bytes:
            query = urlencode({"offset": offset, "len": n})

            def call(timeout: float) -> bytes:
                return self._send("GET", f"/f/{quote(remote)}?{query}", timeout).body

            try:
                return retry(IdempotentOp(f"get {remote}@{offset}", call), budget)
            except DeadlineExceeded as exc:
                raise DownloadFailed(f"{remote}: {exc}") from None

        return download(fetch, size, want, target, DOWNLOAD_STEP)

    def read_bytes(
        self, remote: RelRemotePath, offset: int, length: int, budget: ExecutionBudget
    ) -> bytes:
        query = urlencode({"offset": max(0, offset), "len": max(1, length)})

        def call(timeout: float) -> bytes:
            return self._send("GET", f"/f/{quote(remote)}?{query}", timeout).body

        try:
            return retry(IdempotentOp(f"read {remote}@{offset}", call), budget)
        except DeadlineExceeded as exc:
            raise ProviderUnreachable(
                ProviderObs.TIMEOUT, f"box did not answer reading {remote}: {exc}"
            ) from None


def idempotency_key(run: str, name: str, cmd: str) -> str:
    return hashlib.sha256(json.dumps([run, name, cmd]).encode()).hexdigest()[:32]
