from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

PROTOCOL = 2
PART = ".barge-part."
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}")
SHA = re.compile(r"[0-9a-f]{64}")
UPLOAD = re.compile(r"[0-9a-f]{16,32}")
LS_DEFAULT = 10000
LS_MAX = 100000
READ_MAX = 16 * 1024 * 1024
LOG_TAIL_MAX = 200000
TERMINAL = ("exited", "killed", "lost")


class BadRequest(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


def log(text: str) -> None:
    sys.stderr.write(f"barge agent: {text}\n")
    sys.stderr.flush()


def write_atomic(path: str, data: bytes) -> None:
    tmp = f"{path}.tmp-{secrets.token_hex(4)}"
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def file_sha(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _proc_stat_fields(pid: int) -> list[str]:
    """Return the /proc/{pid}/stat fields after the command name, or [] when absent."""
    try:
        with open(f"/proc/{pid}/stat") as fh:
            raw = fh.read()
    except OSError:
        return []
    rparen = raw.rfind(")")
    if rparen == -1:
        return []
    return raw[rparen + 2 :].split()


def proc_start(pid: int) -> str:
    rest = _proc_stat_fields(pid)
    if rest:
        if rest[0] in ("Z", "X", "x"):
            return ""
        if len(rest) > 19:
            return rest[19]
    try:
        return subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _is_proc_zombie(pid: int) -> bool:
    rest = _proc_stat_fields(pid)
    return bool(rest) and rest[0] in ("Z", "X", "x")


def pid_alive(pid: int | None, start: str) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    if _is_proc_zombie(int(pid)):
        return False
    if start:
        found = proc_start(int(pid))
        return bool(found) and found == start
    return True


def job_name(raw: str) -> str:
    if not NAME.fullmatch(raw) or ".." in raw:
        raise BadRequest(400, "bad job name")
    return raw


class Agent:
    def __init__(
        self,
        root: str,
        token: str,
        runtime: str,
        box_id: str = "",
        setup: str = "",
        setup_done: bool = False,
    ) -> None:
        os.makedirs(root, exist_ok=True)
        self.root = os.path.realpath(root)
        self.token = token
        self.box_id = box_id
        self.setup = setup
        self.setup_done = setup_done
        self.shell = shutil.which("bash") or "/bin/sh"
        self.lock = threading.Lock()
        self.committed: OrderedDict[str, None] = OrderedDict()
        self.jobs_dir = os.path.join(self.root, "jobs")
        os.makedirs(self.jobs_dir, exist_ok=True)
        os.makedirs(runtime, exist_ok=True)
        boot_file = os.path.join(runtime, "boot_id")
        try:
            with open(boot_file) as fh:
                self.boot_id = fh.read().strip()
        except OSError:
            self.boot_id = ""
        if not re.fullmatch(r"[0-9a-f]{16}", self.boot_id):
            self.boot_id = secrets.token_hex(8)
            write_atomic(boot_file, self.boot_id.encode())
        self.agent_id = secrets.token_hex(8)
        self.started = time.time()
        boots_path = os.path.join(self.root, ".boots")
        try:
            with open(boots_path) as fh:
                seen = fh.read().split()
        except OSError:
            seen = []
        if self.boot_id not in seen:
            seen.append(self.boot_id)
            write_atomic(boots_path, " ".join(seen).encode())
        self.boots = len(seen)
        with self.lock:
            self._recover()
            existing_setup = self._load("setup")
            stale_boot = existing_setup is None or existing_setup.get("boot_id") != self.boot_id
            stale_box = bool(
                self.box_id
                and existing_setup is not None
                and existing_setup.get("box_id")
                and existing_setup.get("box_id") != self.box_id
            )
            if self.setup and (stale_boot or stale_box):
                # /w can outlive the container, so a setup record from an older
                # boot (or another box) does not mean setup ran in this boot.
                self._launch("setup", self.setup, False, "setup", restarts=0)

    def raw_path(self, rel: str, *, allow_root: bool = False) -> str:
        text = rel.strip()
        if text in ("", ".", "/", "/w", "/w/"):
            text = ""
        elif text.startswith("/w/"):
            text = text[3:]
        text = text.strip("/")
        parts = text.split("/") if text else []
        if any(p in ("", ".", "..") for p in parts) or "\x00" in text:
            raise BadRequest(400, "path may not contain '..', '.' or empty parts")
        if not parts and not allow_root:
            raise BadRequest(400, "path is the box root")
        if any(PART in p for p in parts):
            raise BadRequest(400, "path names an upload part")
        full = os.path.join(self.root, *parts)
        real = os.path.realpath(full)
        if real != self.root and not real.startswith(self.root + os.sep):
            raise BadRequest(400, "path escapes the box root")
        return full

    def path(self, raw: str, *, allow_root: bool = False) -> str:
        return self.raw_path(unquote(raw), allow_root=allow_root)

    def _job_path(self, name: str, ext: str) -> str:
        return os.path.join(self.jobs_dir, f"{name}.{ext}")

    def _load(self, name: str) -> dict[str, Any] | None:
        try:
            with open(self._job_path(name, "json")) as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _foreign(self, job: dict[str, Any] | None) -> bool:
        """True when a record belongs to a different box sharing this /w."""
        if job is None:
            return False
        other = job.get("box_id")
        return bool(other) and bool(self.box_id) and other != self.box_id

    def _load_for_box(self, name: str) -> dict[str, Any] | None:
        job = self._load(name)
        return None if self._foreign(job) else job

    def _save(self, job: dict[str, Any]) -> None:
        write_atomic(self._job_path(job["name"], "json"), json.dumps(job, sort_keys=True).encode())

    def _exit_code(self, name: str) -> int | None:
        try:
            with open(self._job_path(name, "exit")) as fh:
                return int(fh.read().strip())
        except (OSError, ValueError):
            return None

    def _launch(self, name: str, cmd: str, resume: bool, key: str, restarts: int) -> dict[str, Any]:
        exit_path = self._job_path(name, "exit")
        if os.path.exists(exit_path):
            os.remove(exit_path)
        tmp = exit_path + ".tmp"
        flag = "-lc" if self.shell.endswith("bash") else "-c"
        wrapped = (
            f"{shlex.quote(self.shell)} {flag} {shlex.quote(cmd)}; "
            f"echo $? > {shlex.quote(tmp)} && mv {shlex.quote(tmp)} {shlex.quote(exit_path)}"
        )
        with open(self._job_path(name, "log"), "ab") as out:
            proc = subprocess.Popen(
                [self.shell, "-c", wrapped],
                cwd=self.root,
                stdout=out,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
        job = {
            "name": name,
            "job_id": secrets.token_hex(8),
            "idempotency_key": key,
            "box_id": self.box_id,
            "command_sha256": hashlib.sha256(cmd.encode()).hexdigest(),
            "cmd": cmd,
            "resume": resume,
            "pid": proc.pid,
            "pid_start": proc_start(proc.pid),
            "boot_id": self.boot_id,
            "state": "running",
            "exit_code": None,
            "kill_requested": False,
            "restarts": restarts,
            "started": time.time(),
        }
        self._save(job)
        threading.Thread(target=proc.wait, daemon=True).start()
        return job

    def _settle(self, job: dict[str, Any]) -> dict[str, Any]:
        if job["state"] in TERMINAL:
            return job
        if self._foreign(job):
            job["state"] = "lost"
            self._save(job)
            return job
        code = self._exit_code(job["name"])
        if code is not None:
            killed = bool(job.get("kill_requested")) and code != 0
            job["state"] = "killed" if killed else "exited"
            job["exit_code"] = code
            self._save(job)
            return job
        if job.get("boot_id") == self.boot_id and pid_alive(
            job.get("pid"), job.get("pid_start", "")
        ):
            return job
        code = self._exit_code(job["name"])
        if code is not None:
            return self._settle(job)
        # A resume job from an older boot would have been relaunched by
        # _recover() with the current boot id; anything else is gone.
        if job.get("kill_requested"):
            job["state"] = "killed"
        else:
            job["state"] = "lost"
        self._save(job)
        return job

    def _recover(self) -> None:
        for filename in sorted(os.listdir(self.jobs_dir)):
            if not filename.endswith(".json"):
                continue
            job = self._load(filename[:-5])
            if job is None or job.get("state") in TERMINAL:
                continue
            if self._foreign(job):
                continue
            if self._exit_code(job["name"]) is not None:
                self._settle(job)
                continue
            same_boot = job.get("boot_id") == self.boot_id
            if same_boot and pid_alive(job.get("pid"), job.get("pid_start", "")):
                continue
            if job.get("resume") and not job.get("kill_requested"):
                with open(self._job_path(job["name"], "log"), "ab") as out:
                    out.write(
                        f"\n=== box restarted (boot {self.boots}), resuming job ===\n".encode()
                    )
                self._launch(
                    job["name"],
                    job["cmd"],
                    True,
                    job.get("idempotency_key", ""),
                    restarts=int(job.get("restarts", 0)) + 1,
                )
                continue
            job["state"] = "killed" if job.get("kill_requested") else "lost"
            self._save(job)

    def job_view(self, name: str, tail: int) -> dict[str, Any]:
        job = self._load_for_box(name)
        if job is None:
            raise BadRequest(404, "no such job")
        job = self._settle(job)
        out = {
            "name": name,
            "job_id": job["job_id"],
            "state": job["state"],
            "exit": job["exit_code"],
            "running": job["state"] == "running",
            "pid": job["pid"],
            "boot_id": job["boot_id"],
            "command_sha256": job["command_sha256"],
            "cmd": job["cmd"],
            "resume": job["resume"],
            "restarts": job["restarts"],
            "elapsed": round(time.time() - float(job["started"])),
        }
        log_path = self._job_path(name, "log")
        if tail > 0 and os.path.exists(log_path):
            with open(log_path, "rb") as fh:
                fh.seek(max(0, os.path.getsize(log_path) - min(tail, LOG_TAIL_MAX)))
                out["log"] = fh.read().decode("utf-8", "replace")
        return out

    def run(self, req: dict[str, Any]) -> dict[str, Any]:
        name = job_name(str(req.get("name") or ""))
        cmd = req.get("cmd")
        if not isinstance(cmd, str) or not cmd:
            raise BadRequest(400, "cmd must be a non-empty string")
        key = str(req.get("key") or "")
        digest = hashlib.sha256(cmd.encode()).hexdigest()
        existing = self._load_for_box(name)
        if existing is not None:
            if existing.get("command_sha256") != digest:
                raise BadRequest(409, "a job with this name exists with another command")
            settled = self._settle(existing)
            return {"job_id": settled["job_id"], "pid": settled["pid"], "existing": True}
        job = self._launch(name, cmd, bool(req.get("resume")), key, restarts=0)
        return {"job_id": job["job_id"], "pid": job["pid"], "existing": False}

    def kill(self, name: str) -> dict[str, Any]:
        job = self._load_for_box(job_name(name))
        if job is None:
            raise BadRequest(404, "no such job")
        job = self._settle(job)
        if job["state"] in TERMINAL:
            return {"state": job["state"], "already": True}
        if job.get("boot_id") != self.boot_id:
            # The recorded pid belongs to an older container; killing it here
            # could hit an unrelated process that reused the number.
            job["state"] = "lost"
            self._save(job)
            return {"state": "lost", "already": True}
        job["kill_requested"] = True
        self._save(job)
        try:
            os.killpg(int(job["pid"]), signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        return {"state": "killing", "already": False}

    def commit(self, req: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            target = self.raw_path(str(req.get("path") or ""))
            upload = str(req.get("upload") or "")
            want = str(req.get("sha") or "")
            if not UPLOAD.fullmatch(upload):
                raise BadRequest(400, "upload id must be 16 to 32 lowercase hex characters")
            if not SHA.fullmatch(want):
                raise BadRequest(400, "sha must be 64 lowercase hex characters")
            part = target + PART + upload
            if not os.path.exists(part):
                if os.path.isfile(target) and file_sha(target) == want:
                    self._note_committed(upload)
                    return {"size": os.path.getsize(target), "already": True}
                raise BadRequest(404, "no upload with that id")
            got = file_sha(part)
            if got != want:
                os.remove(part)
                raise BadRequest(422, f"sha256 mismatch, got {got}")
            if os.path.islink(target) or os.path.isdir(target):
                raise BadRequest(409, "target is a folder or a link")
            os.replace(part, target)
            self._note_committed(upload)
            return {"size": os.path.getsize(target), "already": False}

    def _note_committed(self, upload: str) -> None:
        # Bound memory: remember only the most recent 1024 committed upload ids.
        self.committed[upload] = None
        while len(self.committed) > 1024:
            self.committed.popitem(last=False)

    def put(self, rest: str, q: dict[str, str], data: bytes) -> dict[str, Any]:
        target = self.path(rest)
        upload = q.get("upload", "")
        if not UPLOAD.fullmatch(upload):
            raise BadRequest(400, "upload id must be 16 to 32 lowercase hex characters")
        with self.lock:
            if upload in self.committed:
                raise BadRequest(409, "upload already committed")
        offset = int(q.get("offset", "0"))
        total = int(q.get("total", "-1"))
        if offset < 0 or (total >= 0 and offset + len(data) > total):
            raise BadRequest(400, "chunk lies outside the declared size")
        parent = os.path.dirname(target)
        os.makedirs(parent, exist_ok=True)
        real_parent = os.path.realpath(parent)
        if real_parent != self.root and not real_parent.startswith(self.root + os.sep):
            raise BadRequest(400, "path escapes the box root")
        part = target + PART + upload
        fd = os.open(part, os.O_WRONLY | os.O_CREAT, 0o644)
        try:
            os.pwrite(fd, data, offset)
            if total >= 0 and os.fstat(fd).st_size > total:
                os.ftruncate(fd, total)
        finally:
            os.close(fd)
        return {"n": len(data)}

    def listing(self, rest: str, limit: int) -> dict[str, Any]:
        base = self.path(rest, allow_root=True)
        limit = max(1, min(limit, LS_MAX))
        entries: list[dict[str, Any]] = []
        total = 0
        if os.path.isfile(base):
            total = 1
            entries.append(
                {"path": os.path.relpath(base, self.root), "size": os.path.getsize(base)}
            )
        else:
            for dirpath, dirnames, filenames in os.walk(base):
                dirnames[:] = sorted(
                    d for d in dirnames if not os.path.islink(os.path.join(dirpath, d))
                )
                for filename in sorted(filenames):
                    full = os.path.join(dirpath, filename)
                    if PART in filename or os.path.islink(full):
                        continue
                    if dirpath == self.root and filename in (".boots",):
                        continue
                    total += 1
                    if len(entries) < limit:
                        entries.append(
                            {
                                "path": os.path.relpath(full, self.root),
                                "size": os.path.getsize(full),
                            }
                        )
        return {"entries": entries, "total": total, "truncated": total > len(entries)}

    def health(self) -> dict[str, Any]:
        setup = None
        if self.setup:
            setup = self.job_view("setup", 0)
        return {
            "ok": True,
            "protocol": PROTOCOL,
            "boot_id": self.boot_id,
            "agent_id": self.agent_id,
            "boots": self.boots,
            "box_id": self.box_id,
            "uptime": round(time.time() - self.started),
            "time": time.time(),
            "gpu": gpu(),
            "setup": setup,
            "setup_done": self.setup_done,
        }

    def handler(self) -> type[BaseHTTPRequestHandler]:
        agent = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                return

            def reply(self, code: int, body: Any, ctype: str = "application/json") -> None:
                if not isinstance(body, bytes):
                    payload = dict(body) if isinstance(body, dict) else {"value": body}
                    payload["agent"] = "barge"
                    body = json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def body(self) -> bytes:
                n = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(n) if n else b""

            def route(self) -> tuple[str, str, dict[str, str]]:
                parsed = urlparse(self.path)
                parts = parsed.path.lstrip("/").split("/", 1)
                query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
                return parts[0], parts[1] if len(parts) > 1 else "", query

            def authed(self) -> bool:
                given = self.headers.get("X-Box-Token") or ""
                if agent.token and hmac.compare_digest(given.encode(), agent.token.encode()):
                    return True
                self.body()
                self.reply(403, {"error": "bad token"})
                return False

            def serve(self, method: str) -> None:
                if not self.authed():
                    return
                try:
                    kind, rest, q = self.route()
                    data = self.body() if method in ("PUT", "POST") else b""
                    if method == "PUT":
                        if kind != "f":
                            raise BadRequest(404, "unknown route")
                        return self.reply(200, agent.put(rest, q, data))
                    if method == "GET":
                        return self.get(kind, rest, q)
                    req = json.loads(data or b"{}")
                    if not isinstance(req, dict):
                        raise BadRequest(400, "body must be a JSON object")
                    return self.post(kind, rest, req)
                except BadRequest as exc:
                    self.reply(exc.code, {"error": str(exc)})
                except FileNotFoundError:
                    self.reply(404, {"error": "missing"})
                except subprocess.TimeoutExpired:
                    self.reply(504, {"error": "timeout, use a job for long commands"})
                except (ValueError, OSError) as exc:
                    self.reply(400, {"error": f"{type(exc).__name__}: {exc}"})

            def get(self, kind: str, rest: str, q: dict[str, str]) -> None:
                if kind == "health":
                    with agent.lock:
                        return self.reply(200, agent.health())
                if kind == "f":
                    path = agent.path(rest)
                    size = os.path.getsize(path)
                    off = max(0, int(q.get("offset", "0")))
                    n = max(0, min(int(q.get("len", str(size - off))), READ_MAX))
                    with open(path, "rb") as fh:
                        fh.seek(off)
                        return self.reply(200, fh.read(n), "application/octet-stream")
                if kind == "stat":
                    path = agent.path(rest, allow_root=True)
                    if not os.path.exists(path):
                        raise BadRequest(404, "missing")
                    return self.reply(
                        200, {"size": os.path.getsize(path), "isdir": os.path.isdir(path)}
                    )
                if kind == "sha":
                    return self.reply(200, {"sha256": file_sha(agent.path(rest))})
                if kind == "ls":
                    return self.reply(200, agent.listing(rest, int(q.get("limit", LS_DEFAULT))))
                if kind == "job":
                    with agent.lock:
                        return self.reply(
                            200, agent.job_view(job_name(rest), int(q.get("tail", "4000")))
                        )
                if kind == "jobs":
                    with agent.lock:
                        names = sorted(
                            f[:-5] for f in os.listdir(agent.jobs_dir) if f.endswith(".json")
                        )
                        views = {}
                        for job_file in names:
                            job = agent._load_for_box(job_file)
                            if job:
                                views[job_file] = agent.job_view(job_file, 0)
                        return self.reply(200, {"jobs": views})
                raise BadRequest(404, "unknown route")

            def post(self, kind: str, rest: str, req: dict[str, Any]) -> None:
                if kind == "run":
                    with agent.lock:
                        return self.reply(200, agent.run(req))
                if kind == "kill":
                    with agent.lock:
                        return self.reply(200, agent.kill(rest))
                if kind == "commit":
                    return self.reply(200, agent.commit(req))
                if kind == "sh":
                    cmd = req.get("cmd")
                    if not isinstance(cmd, str):
                        raise BadRequest(400, "cmd must be a string")
                    result = subprocess.run(
                        [agent.shell, "-lc" if agent.shell.endswith("bash") else "-c", cmd],
                        cwd=agent.root,
                        capture_output=True,
                        text=True,
                        timeout=float(req.get("timeout", 50)),
                        stdin=subprocess.DEVNULL,
                    )
                    return self.reply(
                        200,
                        {
                            "code": result.returncode,
                            "out": result.stdout[-20000:],
                            "err": result.stderr[-20000:],
                        },
                    )
                if kind == "rm":
                    with agent.lock:
                        path = agent.path(rest)
                        if os.path.isdir(path) and not os.path.islink(path):
                            shutil.rmtree(path)
                        elif os.path.lexists(path):
                            os.remove(path)
                        return self.reply(200, {"removed": True})
                raise BadRequest(404, "unknown route")

            def do_GET(self) -> None:
                self.serve("GET")

            def do_PUT(self) -> None:
                self.serve("PUT")

            def do_POST(self) -> None:
                self.serve("POST")

        return Handler

    def server(self, port: int, host: str = "") -> ThreadingHTTPServer:
        server = ThreadingHTTPServer((host, port), self.handler())
        server.daemon_threads = True
        return server


def gpu() -> str | None:
    try:
        return subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=name,memory.used,memory.total,utilization.gpu",
                "--format=csv,noheader",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None


def main() -> int:
    token = os.environ.get("BOX_TOKEN", "")
    if not token:
        log("BOX_TOKEN is required")
        return 2
    setup_done = bool(os.environ.get("BOX_SETUP_DONE"))
    setup = (
        "" if (setup_done or os.environ.get("BOX_SETUP_DEFER")) else os.environ.get("BOX_SETUP", "")
    )
    agent = Agent(
        root=os.environ.get("BOX_ROOT", "/w"),
        token=token,
        runtime=os.environ.get("BOX_RUNTIME", "/tmp/.barge-runtime"),
        box_id=os.environ.get("BARGE_RUN_ID", ""),
        setup=setup,
        setup_done=setup_done,
    )
    port = int(os.environ.get("BOX_PORT", "8000"))
    log(f"serving on :{port}, root {agent.root}, boot {agent.boot_id}")
    agent.server(port).serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
