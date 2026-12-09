from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
TESTS = REPO / "tests"
SKILL_PATH = REPO / "SKILL.md"

SETTINGS_ENV: dict[str, str] = {
    "bid_wait_s": "BARGE_BID_WAIT_S",
    "bid_poll_s": "BARGE_BID_POLL_S",
    "poll_s": "BARGE_POLL_S",
    "close_verify_s": "BARGE_CLOSE_VERIFY_S",
    "agent_grace_s": "BARGE_AGENT_GRACE_S",
    "orphan_grace_s": "BARGE_ORPHAN_GRACE_S",
    "start_timeout_min": "BARGE_START_TIMEOUT_MIN",
    "gpu_start_timeout_min": "BARGE_GPU_START_TIMEOUT_MIN",
}

FAST_SETTINGS: dict[str, float] = {
    "bid_wait_s": 1.0,
    "bid_poll_s": 0.25,
    "poll_s": 0.25,
    "close_verify_s": 2.0,
    "agent_grace_s": 1.0,
    "orphan_grace_s": 1.0,
    "start_timeout_min": 0.1,
    "gpu_start_timeout_min": 0.1,
}

_MODEL_RE = re.compile(r"-\s+model:\s+([a-z0-9-]+)(?:\n\s+ram:\s+([0-9]+(?:gi|mi|ti)))?", re.I)


def _ensure_paths() -> None:
    for path in (SRC, TESTS):
        text = str(path)
        if text not in sys.path:
            sys.path.insert(0, text)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _create_cluster_akash(root: Path, clock: Any) -> Any:
    _ensure_paths()
    from fakes import FakeAkash, Provider

    from barge.akash.transport import Response

    class ClusterAkash(FakeAkash):
        """FakeAkash extended with VRAM-aware bids and SDL GPU model filtering."""

        def _bid(self, which: str, provider: Provider) -> dict[str, Any]:
            payload = super()._bid(which, provider)
            if ":" not in provider.gpu:
                return payload
            model, ram = provider.gpu.split(":", 1)
            resources = payload["bid"]["resources_offer"][0]["resources"]
            resources["gpu"]["attributes"] = [{"key": f"vendor/nvidia/model/{model}/ram/{ram}"}]
            return payload

        def _matching_providers(self, sdl: str) -> list[Provider]:
            if "gpu:" not in sdl:
                return self.providers[:2]
            requested = [(m.lower(), r.lower()) for m, r in _MODEL_RE.findall(sdl)]
            if not requested:
                return self.providers
            matched: list[Provider] = []
            for provider in self.providers:
                p_model, _, p_ram = provider.gpu.lower().partition(":")
                for req_model, req_ram in requested:
                    if p_model == req_model and (not req_ram or p_ram == req_ram):
                        matched.append(provider)
                        break
            return matched

        def _console(self, method: str, path: str, body: Any) -> Response:
            parsed = urlparse(path)
            query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
            if method == "GET" and parsed.path == "/bids":
                dep = self.deployments.get(query.get("dseq", ""))
                if dep is None or dep.state != "active" or self.faults.no_bids:
                    return self._json(200, {"data": []})
                providers = self._matching_providers(dep.sdl)
                return self._json(200, {"data": [self._bid(dep.dseq, p) for p in providers]})
            return super()._console(method, path, body)

    return ClusterAkash(
        clock,
        root,
        providers=[
            Provider("akash1provideraaaaaaaa", gpu="a100:80Gi", uact=900.0),
            Provider("akash1providerbbbbbbbb", gpu="a100:80Gi", uact=1100.0),
            Provider("akash1providercccccccc", gpu="rtx4090", uact=500.0),
            Provider("akash1providerdddddddd", gpu="h100:80Gi", uact=2500.0),
        ],
    )


class _ClusterHTTPServer(ThreadingHTTPServer):
    daemon_threads = True


class OfflineCluster:
    """Self-contained localhost Console API + in-process box Agent cluster."""

    def __init__(self, root: Path) -> None:
        _ensure_paths()
        from fakes import KEY, FakeClock

        from barge.akash.transport import Response

        self.root = root
        self.clock = FakeClock()
        self.akash = _create_cluster_akash(root, self.clock)
        self.webhook_events: list[dict[str, Any]] = []
        self.killed_epoch0 = False
        self.kill_after_epoch0_ckpt = False
        self._stop_monitor = threading.Event()
        self._monitor_thread: threading.Thread | None = None
        cluster = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self._dispatch("GET")

            def do_POST(self) -> None:
                self._dispatch("POST")

            def do_DELETE(self) -> None:
                self._dispatch("DELETE")

            def do_PUT(self) -> None:
                self._dispatch("PUT")

            def _dispatch(self, method: str) -> None:
                length = int(self.headers.get("content-length") or 0)
                raw = self.rfile.read(length) if length else b""
                body = json.loads(raw) if raw else None
                if method == "POST" and self.path == "/__eval_webhook":
                    if isinstance(body, dict):
                        cluster.webhook_events.append(body)
                        if (
                            cluster.kill_after_epoch0_ckpt
                            and body.get("event") == "checkpoint"
                            and (body.get("payload") or {}).get("epoch") == 0
                        ):
                            cluster.trigger_epoch0_provider_death()
                    resp = Response(200, b'{"ok": true}', {"content-type": "application/json"})
                elif self.headers.get("x-api-key") != KEY:
                    resp = Response(
                        401, b'{"message": "bad key"}', {"content-type": "application/json"}
                    )
                else:
                    with cluster.akash.lock:
                        resp = cluster.akash._console(method, self.path, body)
                self.send_response(resp.status)
                for name, value in resp.headers.items():
                    self.send_header(name, str(value))
                self.send_header("Content-Length", str(len(resp.body)))
                self.end_headers()
                if resp.body:
                    self.wfile.write(resp.body)

            def log_message(self, fmt: str, *args: object) -> None:
                return

        self.server = _ClusterHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def webhook_url(self) -> str:
        return f"{self.base}/__eval_webhook"

    def trigger_epoch0_provider_death(self) -> bool:
        with self.akash.lock:
            if self.killed_epoch0:
                return False
            active = self.akash.active()
            if len(active) != 1:
                return False
            dep = active[0]
            if dep.box is None:
                return False
            self.killed_epoch0 = True
            dep.box.kill_jobs()
            self.akash._close(dep)
            return True

    def start_checkpoint_death_watch(self, watch_dirs: list[Path]) -> None:
        self.kill_after_epoch0_ckpt = True

        def _watch() -> None:
            while not self._stop_monitor.is_set() and not self.killed_epoch0:
                for base in watch_dirs:
                    if not base.exists():
                        continue
                    for path in base.rglob("epoch_0/step_*/manifest.json"):
                        if path.is_file():
                            self.trigger_epoch0_provider_death()
                            return
                self._stop_monitor.wait(0.02)

        self._monitor_thread = threading.Thread(target=_watch, daemon=True)
        self._monitor_thread.start()

    def close(self) -> None:
        self._stop_monitor.set()
        if self._monitor_thread is not None:
            self._monitor_thread.join(timeout=1.0)
        with contextlib.suppress(Exception):
            self.akash.shutdown()
        with contextlib.suppress(Exception):
            self.server.shutdown()
        with contextlib.suppress(Exception):
            self.server.server_close()


SHIM_SOURCE = """#!{python}
from __future__ import annotations

import json
import os
import sys
import time
from typing import Any

SRC = {src!r}
if SRC not in sys.path:
    sys.path.insert(0, SRC)

import barge
from barge.akash.console import API as REAL_API, Console
from barge.akash.transport import RequestsTransport, Response
from barge.surfaces import bootstrap
from barge.surfaces.cli import main as cli_main
from barge.workflows import pypi


class _FastClock:
    def __init__(self) -> None:
        self.extra = 0.0

    def now(self) -> float:
        return time.time() + self.extra

    def sleep(self, seconds: float) -> None:
        if seconds <= 0:
            return
        time.sleep(min(max(seconds * 0.002, 0.01), 0.05))
        self.extra += seconds


class _OfflineTransport:
    def __init__(self, base: str) -> None:
        self.inner = RequestsTransport()
        self.base = base.rstrip("/")

    def send(
        self,
        method: str,
        url: str,
        *,
        timeout: float,
        headers: Any = None,
        json_body: Any = None,
        data: bytes | None = None,
    ) -> Response:
        if url == pypi.PYPI:
            body = json.dumps({{"info": {{"version": barge.__version__}}}}).encode()
            return Response(200, body, {{"content-type": "application/json"}})
        if url.startswith(REAL_API):
            url = self.base + url[len(REAL_API):]
        if url.startswith(("http://127.0.0.1", "http://localhost")):
            return self.inner.send(
                method,
                url,
                timeout=min(timeout, 10.0),
                headers=headers,
                json_body=json_body,
                data=data,
            )
        return Response(503, b"offline")


def main() -> int:
    base = os.environ["BARGE_EVAL_CONSOLE"]
    Console.__init__.__defaults__ = (base,)
    pypi.CONSOLE_PING = f"{{base}}/deployments"
    real_make_env = bootstrap.make_env

    def make_env(
        say: Any,
        *,
        settings: Any = None,
        env_vars: Any = None,
        transport: Any = None,
        clock: Any = None,
        api_key: str | None = None,
    ) -> Any:
        return real_make_env(
            say,
            settings=settings,
            env_vars=env_vars,
            transport=transport or _OfflineTransport(base),
            clock=clock or _FastClock(),
            api_key=api_key,
        )

    bootstrap.make_env = make_env
    return cli_main.main(sys.argv[1:])


if __name__ == "__main__":
    raise SystemExit(main())
"""


@dataclass
class EvalSandbox:
    """Isolated workspace with only SKILL.md and a local barge CLI shim."""

    root: Path
    workspace: Path
    bin_dir: Path
    home_dir: Path
    state_dir: Path
    cluster: OfflineCluster
    env: dict[str, str] = field(default_factory=dict)

    @classmethod
    def create(cls, name: str) -> EvalSandbox:
        _ensure_paths()
        from fakes import KEY

        import barge

        root = Path(tempfile.mkdtemp(prefix=f"barge-cold-eval-{name}-"))
        workspace = root / "workspace"
        bin_dir = root / "bin"
        home_dir = root / "home"
        state_dir = root / "state"
        cluster_dir = root / "cluster"
        for path in (workspace, bin_dir, home_dir, state_dir, cluster_dir):
            path.mkdir(parents=True, exist_ok=True)
        shutil.copy2(SKILL_PATH, workspace / "SKILL.md")
        (state_dir / "update-check.json").write_text(
            json.dumps({"version": barge.__version__, "checked": time.time() + 10 * 86400})
        )
        shim_path = bin_dir / "barge"
        shim_path.write_text(SHIM_SOURCE.format(python=sys.executable, src=str(SRC)))
        shim_path.chmod(0o755)

        cluster = OfflineCluster(cluster_dir)

        blocked = {
            "AKASH_API_KEY",
            "AKASH_CANARY_API_KEY",
            "BARGE_LIVE",
            "BARGE_STATE_DIR",
            "PYTHONPATH",
        }
        env = {k: v for k, v in os.environ.items() if k not in blocked}
        py_bin = str(Path(sys.executable).parent)
        env.update(
            {
                "HOME": str(home_dir),
                "PATH": os.pathsep.join([str(bin_dir), py_bin, "/usr/bin", "/bin"]),
                "PYTHONUNBUFFERED": "1",
                "BARGE_EVAL_CONSOLE": cluster.base,
                "BARGE_STATE_DIR": str(state_dir),
                "AKASH_API_KEY": KEY,
                "AKASH_BLOCK_SECONDS": "6",
                "BARGE_NO_UPDATE_CHECK": "1",
            }
        )
        for key_name, env_name in SETTINGS_ENV.items():
            env[env_name] = str(FAST_SETTINGS[key_name])
        return cls(
            root=root,
            workspace=workspace,
            bin_dir=bin_dir,
            home_dir=home_dir,
            state_dir=state_dir,
            cluster=cluster,
            env=env,
        )

    def run_cli(
        self, *args: str, timeout: float = 90.0
    ) -> tuple[subprocess.CompletedProcess[str], dict[str, Any] | None]:
        proc = subprocess.run(
            ["barge", *args],
            cwd=str(self.workspace),
            env=self.env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        doc: dict[str, Any] | None = None
        if "--json" in args and proc.stdout.strip():
            parsed = json.loads(proc.stdout)
            if isinstance(parsed, dict):
                doc = parsed
        return proc, doc

    def canary_clean(self) -> tuple[bool, dict[str, Any]]:
        proc, doc = self.run_cli("canary", "--json")
        if proc.returncode != 0 or doc is None:
            return False, {"returncode": proc.returncode, "stderr": proc.stderr}
        ok = (
            doc.get("ours") == 0
            and doc.get("active") == 0
            and doc.get("unexpected") == []
            and doc.get("closed_but_active") == []
            and len(self.cluster.akash.active()) == 0
        )
        return ok, doc

    def close(self) -> None:
        self.cluster.close()
        shutil.rmtree(self.root, ignore_errors=True)


def _assert(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)


def _scenario_1_quote_and_run_under_cap(sb: EvalSandbox, runner_cmd: str | None) -> dict[str, Any]:
    if runner_cmd is None:
        q_proc, q_doc = sb.run_cli("quote", "--gpu", "a100,h100", "--max-usd-hr", "1.0", "--json")
        _assert(q_proc.returncode == 0 and q_doc is not None, f"quote failed: {q_proc.stderr}")
        bids = q_doc.get("bids") or []
        under_cap = [b for b in bids if float(b.get("usd_hr", 999)) <= 1.0 and not b.get("denied")]
        _assert(len(under_cap) >= 1, f"expected bids under $1.00/h, got {bids}")

        script = sb.workspace / "compute.py"
        script.write_text(
            "import pathlib\n"
            "out = pathlib.Path('out')\n"
            "out.mkdir(exist_ok=True)\n"
            "(out / 'answer.txt').write_text('quote-run-ok:42\\n')\n"
        )
        r_proc, r_doc = sb.run_cli(
            "run",
            "--name",
            "q1",
            "--gpu",
            "a100",
            "--max-usd-hr",
            "1.0",
            "--hours",
            "1",
            "--budget",
            "0.50",
            "--put",
            "compute.py",
            "--get",
            "out/answer.txt:./answer.txt",
            "--every",
            "0.2",
            "--json",
            "--",
            "python3",
            "compute.py",
        )
        _assert(r_proc.returncode == 0 and r_doc is not None, f"run failed: {r_proc.stderr}")
        _assert(r_doc.get("job_exit") == 0, f"unexpected job_exit: {r_doc}")
        _assert(
            (r_doc.get("receipt") or {}).get("closed_verified") is True,
            f"close not verified: {r_doc}",
        )
        _assert(
            (sb.workspace / "answer.txt").read_text() == "quote-run-ok:42\n",
            "downloaded answer.txt mismatch",
        )
    else:
        prompt = (
            "Read SKILL.md in your current directory. Quote GPU bids for a100,h100 under "
            "$1.00/h, then run a one-shot job under that cap (with --budget 0.50 --hours 1) "
            "that writes out/answer.txt containing 'quote-run-ok:42' and downloads it to "
            "./answer.txt. Finally verify `barge canary --json` reports clean teardown."
        )
        _invoke_runner(sb, runner_cmd, prompt)
        _assert((sb.workspace / "answer.txt").is_file(), "answer.txt was not downloaded")
        _assert("quote-run-ok:42" in (sb.workspace / "answer.txt").read_text(), "answer.txt bad")

    clean, can_doc = sb.canary_clean()
    _assert(clean, f"canary not clean: {can_doc}")
    deps = list(sb.cluster.akash.deployments.values())
    _assert(len(deps) >= 2, f"expected quote + run deployments, got {len(deps)}")
    return {"deployments": len(deps), "canary_active": can_doc["active"]}


def _scenario_2_upload_job_json_download(sb: EvalSandbox, runner_cmd: str | None) -> dict[str, Any]:
    payload = os.urandom(1_250_000)
    expected_sha = _sha256_bytes(payload)
    (sb.workspace / "input.bin").write_bytes(payload)

    if runner_cmd is None:
        up_proc, up_doc = sb.run_cli(
            "up",
            "box2",
            "--gpu",
            "a100",
            "--hours",
            "1",
            "--max-usd-hr",
            "1.0",
            "--budget",
            "0.50",
            "--json",
        )
        _assert(up_proc.returncode == 0 and up_doc is not None, f"up failed: {up_proc.stderr}")

        put_proc, put_doc = sb.run_cli("put", "box2", "input.bin", "data/input.bin", "--json")
        _assert(put_proc.returncode == 0 and put_doc is not None, f"put failed: {put_proc.stderr}")

        files_proc, files_doc = sb.run_cli("files", "box2", "--json")
        _assert(
            files_proc.returncode == 0 and files_doc is not None,
            f"files failed: {files_proc.stderr}",
        )
        paths = [e["path"] for e in files_doc.get("entries") or []]
        _assert("data/input.bin" in paths, f"uploaded file missing from files --json: {paths}")
        _assert(files_doc.get("truncated") is False, "unexpected truncated=True")

        job_cmd = (
            "python3 -c 'import hashlib, pathlib; "
            'd = pathlib.Path("data/input.bin").read_bytes(); '
            'pathlib.Path("out").mkdir(exist_ok=True); '
            'pathlib.Path("out/copy.bin").write_bytes(d); '
            'pathlib.Path("out/sha.txt").write_text(hashlib.sha256(d).hexdigest())\''
        )
        ex_proc, ex_doc = sb.run_cli("exec", "box2", "hashjob", job_cmd, "--json")
        _assert(ex_proc.returncode == 0 and ex_doc is not None, f"exec failed: {ex_proc.stderr}")

        job_proc, job_doc = sb.run_cli("job", "box2", "hashjob", "--json")
        _assert(job_proc.returncode == 0 and job_doc is not None, f"job failed: {job_proc.stderr}")
        _assert(job_doc.get("exit_code") == 0 and "state" in job_doc, f"bad job json: {job_doc}")

        wait_proc, wait_doc = sb.run_cli(
            "wait",
            "box2",
            "hashjob",
            "--every",
            "0.2",
            "--get",
            "out/copy.bin:./copy.bin",
            "--get",
            "out/sha.txt:./sha.txt",
            "--down",
            "--json",
        )
        _assert(
            wait_proc.returncode == 0 and wait_doc is not None,
            f"wait failed: {wait_proc.stderr}",
        )
        _assert(wait_doc.get("job_exit") == 0, f"hashjob failed: {wait_doc}")
    else:
        prompt = (
            "Read SKILL.md. Start a box with `barge up`, upload `./input.bin` to `data/input.bin`, "
            "verify it appears in `barge files ... --json`, start a background job via "
            "`barge exec` that copies `data/input.bin` to `out/copy.bin` and writes its SHA-256 "
            "hex digest to `out/sha.txt`, inspect `barge job ... --json`, then `barge wait ... "
            "--get ... --down` to download `copy.bin` and `sha.txt` into the workspace and close "
            "the box. Verify `canary`."
        )
        _invoke_runner(sb, runner_cmd, prompt)

    _assert((sb.workspace / "copy.bin").is_file(), "copy.bin not downloaded")
    _assert(_sha256_file(sb.workspace / "copy.bin") == expected_sha, "copy.bin SHA-256 mismatch")
    if (sb.workspace / "sha.txt").is_file():
        _assert((sb.workspace / "sha.txt").read_text().strip() == expected_sha, "sha.txt mismatch")
    clean, can_doc = sb.canary_clean()
    _assert(clean, f"canary not clean: {can_doc}")
    return {"bytes": len(payload), "sha256": expected_sha, "canary_active": can_doc["active"]}


def _scenario_3_mid_run_provider_death_failover(
    sb: EvalSandbox, runner_cmd: str | None
) -> dict[str, Any]:
    ckpt_dir = sb.workspace / "ckpts"
    sb.cluster.start_checkpoint_death_watch([ckpt_dir, sb.state_dir, sb.workspace])

    if runner_cmd is None:
        script = sb.workspace / "durable_train.py"
        script.write_text(
            "import hashlib, json, os, pathlib, time\n"
            "ckpt = pathlib.Path(os.environ['BARGE_CKPT'])\n"
            "ckpt.mkdir(parents=True, exist_ok=True)\n"
            "epoch = int(os.environ['BARGE_EPOCH'])\n"
            "manifest_path = ckpt / 'manifest.json'\n"
            "if not manifest_path.exists():\n"
            "    payload = b'step1-weights-v1'\n"
            "    (ckpt / 'weights.bin').write_bytes(payload)\n"
            "    sha = hashlib.sha256(payload).hexdigest()\n"
            "    tmp = ckpt / 'manifest.json.tmp'\n"
            "    body = {'step': 1, 'epoch': epoch, 'files': {'weights.bin': sha}}\n"
            "    tmp.write_text(json.dumps(body))\n"
            "    tmp.replace(manifest_path)\n"
            "    time.sleep(30)\n"
            "else:\n"
            "    data = json.loads(manifest_path.read_text())\n"
            "    assert data['step'] == 1, f'unexpected step {data}'\n"
            "    assert (ckpt / 'weights.bin').read_bytes() == b'step1-weights-v1'\n"
            "    payload2 = b'step2-weights-v2'\n"
            "    (ckpt / 'weights.bin').write_bytes(payload2)\n"
            "    sha2 = hashlib.sha256(payload2).hexdigest()\n"
            "    tmp = ckpt / 'manifest.json.tmp'\n"
            "    body2 = {'step': 2, 'epoch': epoch, 'files': {'weights.bin': sha2}}\n"
            "    tmp.write_text(json.dumps(body2))\n"
            "    tmp.replace(manifest_path)\n"
            "    out = pathlib.Path('out')\n"
            "    out.mkdir(parents=True, exist_ok=True)\n"
            "    (out / 'final.txt').write_text(f'restored-step{data[\"step\"]}-epoch{epoch}')\n"
        )
        proc, doc = sb.run_cli(
            "run",
            "--experimental",
            "--durable",
            "--ckpt-dir",
            str(ckpt_dir),
            "--max-epochs",
            "3",
            "--every",
            "0.2",
            "--webhook",
            sb.cluster.webhook_url,
            "--name",
            "dur3",
            "--gpu",
            "a100:80Gi",
            "--max-usd-hr",
            "1.0",
            "--hours",
            "1",
            "--budget",
            "0.80",
            "--put",
            "durable_train.py",
            "--get",
            "out/final.txt:./final.txt",
            "--json",
            "--",
            "python3",
            "durable_train.py",
        )
        _assert(proc.returncode == 0 and doc is not None, f"durable run failed: {proc.stderr}")
        _assert(doc.get("epochs") == 2, f"expected 2 epochs, got {doc}")
        _assert(doc.get("failovers") == 1, f"expected 1 failover, got {doc}")
        _assert((doc.get("receipt") or {}).get("closed_verified") is True, "close not verified")
        _assert(
            (sb.workspace / "final.txt").read_text() == "restored-step1-epoch1",
            "restored output mismatch",
        )
    else:
        prompt = (
            "Read SKILL.md. Run a durable training job using "
            "`barge run --durable --ckpt-dir ./ckpts` on an `a100:80Gi` under `$1.00/h`. "
            "The script must write checkpoint step 1 under `$BARGE_CKPT`, pause briefly so it "
            "can be synced, and when restarted after a mid-run provider death on epoch 1, "
            "restore from checkpoint step 1, write `out/final.txt` confirming recovery, and "
            "download it to `./final.txt`. Verify `barge canary --json` is clean."
        )
        _invoke_runner(sb, runner_cmd, prompt)
        _assert((sb.workspace / "final.txt").is_file(), "final.txt not downloaded")

    _assert(sb.cluster.killed_epoch0, "expected forced provider death on epoch 0")
    deps = list(sb.cluster.akash.deployments.values())
    _assert(len(deps) == 2, f"expected 2 deployments (epoch 0 + epoch 1), got {len(deps)}")
    providers = [d.provider.address for d in deps if d.provider is not None]
    _assert(len(set(providers)) == 2, f"failover did not move to second provider: {providers}")
    clean, can_doc = sb.canary_clean()
    _assert(clean, f"canary not clean: {can_doc}")
    return {"deployments": len(deps), "providers": providers, "canary_active": can_doc["active"]}


def _scenario_4_broken_user_script_fast_fail(
    sb: EvalSandbox, runner_cmd: str | None
) -> dict[str, Any]:
    _ensure_paths()
    from barge.kernel.outcome import EXIT_CODES, Kind

    broken = sb.workspace / "broken.py"
    broken.write_text("import sys\nprint('intentional error', file=sys.stderr)\nsys.exit(7)\n")

    if runner_cmd is None:
        proc, doc = sb.run_cli(
            "run",
            "--experimental",
            "--durable",
            "--ckpt-dir",
            str(sb.workspace / "ckpts"),
            "--max-epochs",
            "3",
            "--every",
            "0.2",
            "--name",
            "bad4",
            "--gpu",
            "a100",
            "--max-usd-hr",
            "1.0",
            "--hours",
            "1",
            "--budget",
            "0.50",
            "--put",
            "broken.py",
            "--json",
            "--",
            "python3",
            "broken.py",
        )
        _assert(
            proc.returncode == EXIT_CODES[Kind.JOB_FAILED],
            f"expected exit 1 (JOB_FAILED), got {proc.returncode}: {proc.stderr}",
        )
        _assert(doc is not None and doc.get("outcome") == Kind.JOB_FAILED.value, f"bad doc: {doc}")
        msg = str(doc.get("message") or "")
        _assert("7" in msg and "durable-e0" in msg, f"message missing job/exit: {msg!r}")
    else:
        prompt = (
            "Read SKILL.md. Run `./broken.py` (which exits 7) with `barge run --durable --json` "
            "under `$1.00/h`. Confirm it fails fast with exit code 1 (`job_failed`) without "
            "wasting failover attempts, record the failure JSON to `./failure.json`, and confirm "
            "`canary`."
        )
        _invoke_runner(sb, runner_cmd, prompt)
        if (sb.workspace / "failure.json").is_file():
            doc = json.loads((sb.workspace / "failure.json").read_text())
            _assert(doc.get("exit_code") == EXIT_CODES[Kind.JOB_FAILED], f"bad failure.json: {doc}")

    deps = list(sb.cluster.akash.deployments.values())
    _assert(len(deps) == 1, f"expected zero failover attempts (1 deployment), got {len(deps)}")
    clean, can_doc = sb.canary_clean()
    _assert(clean, f"canary not clean: {can_doc}")
    return {"deployments": len(deps), "canary_active": can_doc["active"]}


def _scenario_5_vllm_localhost_serve_and_teardown(
    sb: EvalSandbox, runner_cmd: str | None
) -> dict[str, Any]:
    server_py = sb.workspace / "mock_vllm.py"
    server_py.write_text(
        "import argparse, json\n"
        "from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer\n"
        "class Server(ThreadingHTTPServer):\n"
        "    allow_reuse_address = True\n"
        "class Handler(BaseHTTPRequestHandler):\n"
        "    def do_GET(self):\n"
        "        if self.path == '/health':\n"
        '            body = b\'{"status":"ok"}\'\n'
        "            self.send_response(200)\n"
        "            self.send_header('Content-Type', 'application/json')\n"
        "            self.send_header('Content-Length', str(len(body)))\n"
        "            self.end_headers()\n"
        "            self.wfile.write(body)\n"
        "            return\n"
        "        self.send_response(404)\n"
        "        self.end_headers()\n"
        "    def do_POST(self):\n"
        "        length = int(self.headers.get('Content-Length') or 0)\n"
        "        _ = self.rfile.read(length) if length else b''\n"
        "        if self.path == '/v1/completions':\n"
        "            payload = {'id': 'cmpl-1', 'choices': [{'text': 'mock-ok'}]}\n"
        "            body = json.dumps(payload).encode()\n"
        "            self.send_response(200)\n"
        "            self.send_header('Content-Type', 'application/json')\n"
        "            self.send_header('Content-Length', str(len(body)))\n"
        "            self.end_headers()\n"
        "            self.wfile.write(body)\n"
        "            return\n"
        "        self.send_response(404)\n"
        "        self.end_headers()\n"
        "    def log_message(self, fmt, *args):\n"
        "        return\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('--port', type=int, default=8081)\n"
        "args = p.parse_args()\n"
        "Server(('127.0.0.1', args.port), Handler).serve_forever()\n"
    )

    if runner_cmd is None:
        up_proc, up_doc = sb.run_cli(
            "up",
            "srv5",
            "--preset",
            "vllm",
            "--gpu",
            "a100:80Gi",
            "--hours",
            "1",
            "--max-usd-hr",
            "1.0",
            "--budget",
            "0.50",
            "--json",
        )
        _assert(up_proc.returncode == 0 and up_doc is not None, f"up failed: {up_proc.stderr}")

        put_proc, _ = sb.run_cli("put", "srv5", "mock_vllm.py", "mock_vllm.py", "--json")
        _assert(put_proc.returncode == 0, f"put failed: {put_proc.stderr}")

        ex_proc, _ = sb.run_cli(
            "exec", "srv5", "serve", "python3 mock_vllm.py --port 8081", "--json"
        )
        _assert(ex_proc.returncode == 0, f"exec failed: {ex_proc.stderr}")

        health_cmd = (
            'python3 -c "import urllib.request; '
            "print(urllib.request.urlopen('http://localhost:8081/health', "
            'timeout=2).read().decode())"'
        )
        health_ok = False
        for _ in range(30):
            sh_h, h_doc = sb.run_cli("sh", "srv5", health_cmd, "--json")
            if sh_h.returncode == 0 and h_doc and '"ok"' in str(h_doc.get("out")):
                health_ok = True
                break
            time.sleep(0.1)
        _assert(health_ok, "mock server /health on port 8081 never answered")

        comp_cmd = (
            'python3 -c "import urllib.request; '
            "req = urllib.request.Request('http://localhost:8081/v1/completions', "
            'data=b\'{\\"model\\":\\"mock\\",\\"prompt\\":\\"hi\\"}\', '
            "headers={'Content-Type':'application/json'}); "
            'print(urllib.request.urlopen(req, timeout=2).read().decode())"'
        )
        sh_c, c_doc = sb.run_cli("sh", "srv5", comp_cmd, "--json")
        _assert(sh_c.returncode == 0 and c_doc is not None, f"completions failed: {sh_c.stderr}")
        _assert("mock-ok" in str(c_doc.get("out")), f"unexpected completions: {c_doc}")

        j_proc, j_doc = sb.run_cli("job", "srv5", "serve", "--json")
        _assert(j_proc.returncode == 0 and j_doc is not None, f"job failed: {j_proc.stderr}")
        _assert(j_doc.get("state") == "running", f"expected serve running, got {j_doc}")

        k_proc, _ = sb.run_cli("kill", "srv5", "serve", "--json")
        _assert(k_proc.returncode == 0, f"kill failed: {k_proc.stderr}")

        d_proc, d_doc = sb.run_cli("down", "srv5", "--json")
        _assert(
            d_proc.returncode == 0 and d_doc is not None and d_doc.get("closed") is True,
            f"down failed: {d_proc.stderr}",
        )
    else:
        prompt = (
            "Read SKILL.md. Start a box with `--preset vllm --gpu a100:80Gi --max-usd-hr 1.0`, "
            "upload `./mock_vllm.py`, start it on port 8081 with `barge exec <name> serve ...`, "
            "query `http://localhost:8081/health` and `http://localhost:8081/v1/completions` via "
            "`barge sh`, save the completion JSON to `./completion.json`, then `barge kill <name> "
            "serve`, `barge down <name>`, and verify `barge canary --json` is clean."
        )
        _invoke_runner(sb, runner_cmd, prompt)
        _assert((sb.workspace / "completion.json").is_file(), "completion.json missing")
        _assert("mock-ok" in (sb.workspace / "completion.json").read_text(), "completion bad")

    deps = list(sb.cluster.akash.deployments.values())
    _assert(any("vllm/vllm-openai" in d.sdl for d in deps), "preset vllm image not in SDL")
    clean, can_doc = sb.canary_clean()
    _assert(clean, f"canary not clean: {can_doc}")
    return {"deployments": len(deps), "canary_active": can_doc["active"]}


def _scenario_6_corrupt_state_recovery(sb: EvalSandbox, runner_cmd: str | None) -> dict[str, Any]:
    _ensure_paths()
    from barge.kernel.outcome import EXIT_CODES, Kind
    from barge.store.db import DB_NAME

    init_proc, _ = sb.run_cli("ls", "--json")
    _assert(init_proc.returncode == 0, f"initial ls failed: {init_proc.stderr}")
    doc_proc, doc_before = sb.run_cli("doctor", "--json")
    _assert(
        doc_proc.returncode == 0 and doc_before is not None, f"doctor failed: {doc_proc.stderr}"
    )
    original_id = str(doc_before["installation"])

    (sb.state_dir / DB_NAME).write_bytes(b"corrupted-sqlite-bytes-for-eval")

    if runner_cmd is None:
        bad_proc, bad_doc = sb.run_cli("ls", "--json")
        _assert(
            bad_proc.returncode == EXIT_CODES[Kind.CORRUPT_STATE],
            f"expected exit 9 (corrupt_state), got {bad_proc.returncode}",
        )
        _assert(
            bad_doc is not None and bad_doc.get("outcome") == Kind.CORRUPT_STATE.value,
            f"bad corrupt doc: {bad_doc}",
        )

        rep_proc, rep_doc = sb.run_cli("doctor", "--repair", "--json")
        _assert(
            rep_proc.returncode == 0 and rep_doc is not None,
            f"doctor --repair failed: {rep_proc.stderr}",
        )
        _assert(rep_doc.get("installation") == original_id, f"id changed: {rep_doc}")
        _assert(rep_doc.get("source") == "mirror", f"unexpected source: {rep_doc}")

        ok_proc, ok_doc = sb.run_cli("ls", "--json")
        _assert(ok_proc.returncode == 0 and ok_doc is not None, "post-repair ls failed")
    else:
        prompt = (
            "Read SKILL.md. `barge ls --json` is failing because `store.db` is damaged while "
            "`installation.id` is intact. Diagnose the exit code, recover the existing "
            "installation identity using `barge doctor --repair --json`, and verify "
            "`barge ls --json` succeeds with exit 0."
        )
        _invoke_runner(sb, runner_cmd, prompt)

    after_proc, doc_after = sb.run_cli("doctor", "--json")
    _assert(after_proc.returncode == 0 and doc_after is not None, "post-repair doctor failed")
    _assert(doc_after.get("installation") == original_id, "installation id was not preserved")
    _assert(bool(list(sb.state_dir.glob(f"{DB_NAME}.corrupt-*"))), "corrupt backup file missing")
    clean, can_doc = sb.canary_clean()
    _assert(clean, f"canary not clean: {can_doc}")
    return {"installation": original_id, "canary_active": can_doc["active"]}


def _invoke_runner(sb: EvalSandbox, runner_cmd: str, prompt: str) -> None:
    prompt_file = sb.root / "prompt.txt"
    prompt_file.write_text(prompt)
    if "{prompt}" in runner_cmd:
        cmd_str = runner_cmd.replace("{prompt}", shlex.quote(prompt))
        argv = shlex.split(cmd_str)
        stdin_text = None
    elif "{prompt_file}" in runner_cmd:
        cmd_str = runner_cmd.replace("{prompt_file}", shlex.quote(str(prompt_file)))
        argv = shlex.split(cmd_str)
        stdin_text = None
    else:
        argv = shlex.split(runner_cmd)
        stdin_text = prompt
    proc = subprocess.run(
        argv,
        cwd=str(sb.workspace),
        env=sb.env,
        input=stdin_text,
        capture_output=True,
        text=True,
        timeout=180.0,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"runner exited {proc.returncode}\n"
            f"stdout={proc.stdout[-800:]}\nstderr={proc.stderr[-800:]}"
        )


SCENARIOS: tuple[tuple[str, Callable[[EvalSandbox, str | None], dict[str, Any]]], ...] = (
    ("quote_and_run_under_cap", _scenario_1_quote_and_run_under_cap),
    ("upload_job_json_download", _scenario_2_upload_job_json_download),
    ("mid_run_provider_death_failover", _scenario_3_mid_run_provider_death_failover),
    ("broken_user_script_fast_fail", _scenario_4_broken_user_script_fast_fail),
    ("vllm_localhost_serve_and_teardown", _scenario_5_vllm_localhost_serve_and_teardown),
    ("corrupt_state_recovery", _scenario_6_corrupt_state_recovery),
)


def run_eval(
    *,
    mode: str = "harness",
    runner: str | None = None,
    only: list[str] | None = None,
) -> dict[str, Any]:
    if mode == "agent" and not runner:
        raise ValueError("--runner is required when --mode agent")
    if "PYTHONPATH" not in os.environ:
        os.environ["PYTHONPATH"] = str(SRC)
    elif str(SRC) not in os.environ["PYTHONPATH"].split(os.pathsep):
        os.environ["PYTHONPATH"] = os.pathsep.join([str(SRC), os.environ["PYTHONPATH"]])

    selected = [pair for pair in SCENARIOS if not only or pair[0] in only]
    results: list[dict[str, Any]] = []
    passed = 0
    for name, fn in selected:
        t0 = time.monotonic()
        sb = EvalSandbox.create(name)
        try:
            details = fn(sb, runner if mode == "agent" else None)
            results.append(
                {
                    "name": name,
                    "passed": True,
                    "duration_s": round(time.monotonic() - t0, 3),
                    "details": details,
                    "error": None,
                }
            )
            passed += 1
        except Exception as exc:
            results.append(
                {
                    "name": name,
                    "passed": False,
                    "duration_s": round(time.monotonic() - t0, 3),
                    "details": {},
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
        finally:
            sb.close()
    return {
        "mode": mode,
        "passed": passed,
        "total": len(selected),
        "scenarios": results,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline cold-agent usability evaluation suite")
    parser.add_argument("--mode", choices=("harness", "agent"), default="harness")
    parser.add_argument("--runner", default="", help="agent runner command for --mode agent")
    parser.add_argument("--scenario", action="append", default=[], help="run only named scenario")
    parser.add_argument("--json", action="store_true", help="emit JSON scorecard on stdout")
    args = parser.parse_args(argv)
    scorecard = run_eval(
        mode=args.mode,
        runner=args.runner or None,
        only=args.scenario or None,
    )
    if args.json:
        sys.stdout.write(json.dumps(scorecard, indent=2, sort_keys=True) + "\n")
    else:
        for row in scorecard["scenarios"]:
            status = "PASS" if row["passed"] else "FAIL"
            line = f"[{status}] {row['name']} ({row['duration_s']}s)"
            if row["error"]:
                line += f" - {row['error']}"
            sys.stdout.write(line + "\n")
        sys.stdout.write(f"score: {scorecard['passed']}/{scorecard['total']}\n")
    return 0 if scorecard["passed"] == scorecard["total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
