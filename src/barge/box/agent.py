from __future__ import annotations

import fcntl
import hashlib
import json
import os
import secrets
import shlex
import shutil
import subprocess
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

TOKEN = os.environ.get("BOX_TOKEN", "")
ROOT = os.environ.get("BOX_ROOT", "/w")
PORT = int(os.environ.get("BOX_PORT", "8000"))
SETUP = "" if os.environ.get("BOX_SETUP_DONE") else os.environ.get("BOX_SETUP", "")
SHELL = shutil.which("bash") or "/bin/sh"
JOBS: dict[str, dict] = {}
BOX_ID = os.environ.get("BARGE_RUN_ID", "")

BOOT_ID = secrets.token_hex(6)
BOOT_T = time.time()
try:
    BOOTS = int(open(f"{ROOT}/.boots").read()) + 1
except Exception:
    BOOTS = 1


def safe(path: str) -> str:
    root = os.path.realpath(ROOT)
    raw = unquote(path)
    if raw == ROOT or raw.rstrip("/") == ROOT:
        raw = ""
    elif raw.startswith(ROOT + "/"):
        raw = raw[len(ROOT) + 1 :]
    full = os.path.realpath(os.path.join(root, raw.lstrip("/")))
    if full == root or full.startswith(root + os.sep):
        return full
    raise ValueError("path escapes root")


def write_boots() -> None:
    os.makedirs(ROOT, exist_ok=True)
    with open(f"{ROOT}/.boots", "w") as fh:
        fh.write(str(BOOTS))


def sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def root_path() -> str:
    return os.path.realpath(ROOT)


def job_dir() -> str:
    return f"{ROOT}/jobs"


def lock_job(name: str):
    os.makedirs(job_dir(), exist_ok=True)
    handle = open(f"{job_dir()}/{name}.lock", "w")
    fcntl.flock(handle, fcntl.LOCK_EX)
    return handle


def read_meta(name: str) -> dict | None:
    try:
        return json.load(open(f"{job_dir()}/{name}.json"))
    except Exception:
        return None


def write_meta(name: str, meta: dict) -> None:
    os.makedirs(job_dir(), exist_ok=True)
    tmp = f"{job_dir()}/{name}.json.tmp"
    with open(tmp, "w") as fh:
        json.dump(meta, fh)
    os.replace(tmp, f"{job_dir()}/{name}.json")


def pid_alive(pid: int | str | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except Exception:
        return False


def write_exit(name: str, code: int) -> None:
    os.makedirs(job_dir(), exist_ok=True)
    tmp = f"{job_dir()}/{name}.exit.tmp"
    with open(tmp, "w") as fh:
        fh.write(str(code))
    os.replace(tmp, f"{job_dir()}/{name}.exit")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def reply(self, code: int, body=b"", ctype: str = "application/json") -> None:
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def body(self) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def route(self):
        parsed = urlparse(self.path)
        parts = parsed.path.lstrip("/").split("/", 1)
        return (
            parts[0],
            parts[1] if len(parts) > 1 else "",
            {k: v[0] for k, v in parse_qs(parsed.query).items()},
        )

    def authed(self) -> bool:
        if TOKEN and self.headers.get("X-Box-Token") == TOKEN:
            return True
        self.body()
        self.reply(403, {"error": "bad token"})
        return False

    def do_GET(self):
        if not self.authed():
            return
        try:
            kind, rest, q = self.route()
            if kind == "health":
                return self.reply(
                    200,
                    {
                        "ok": True,
                        "time": time.time(),
                        "boot_id": BOOT_ID,
                        "boots": BOOTS,
                        "uptime": round(time.time() - BOOT_T),
                        "gpu": gpu(),
                        "setup": job_info("setup", 0) if SETUP else None,
                    },
                )
            if kind == "f":
                path = safe(rest)
                size = os.path.getsize(path)
                off = int(q.get("offset", 0))
                n = int(q.get("len", size - off))
                with open(path, "rb") as fh:
                    fh.seek(off)
                    data = fh.read(max(0, n))
                return self.reply(200, data, "application/octet-stream")
            if kind == "stat":
                path = safe(rest)
                if not os.path.exists(path):
                    return self.reply(404, {"error": "missing"})
                return self.reply(
                    200, {"size": os.path.getsize(path), "isdir": os.path.isdir(path)}
                )
            if kind == "sha":
                digest = hashlib.sha256()
                with open(safe(rest), "rb") as fh:
                    for chunk in iter(lambda: fh.read(1 << 20), b""):
                        digest.update(chunk)
                return self.reply(200, {"sha256": digest.hexdigest()})
            if kind == "ls":
                path = safe(rest)
                out = []
                base = os.path.realpath(ROOT)
                for dirpath, _, filenames in os.walk(path):
                    for name in filenames:
                        if name.endswith(".barge-part"):
                            continue
                        full = os.path.join(dirpath, name)
                        out.append([os.path.relpath(full, base), os.path.getsize(full)])
                    if len(out) > 5000:
                        break
                return self.reply(200, out)
            if kind == "job":
                if not rest or "/" in rest or rest.startswith("."):
                    return self.reply(400, {"error": "bad job name"})
                return self.reply(200, job_info(rest, int(q.get("tail", 4000))))
            if kind == "jobs":
                names = sorted(
                    set(JOBS) | {f[:-5] for f in os.listdir(f"{ROOT}/jobs") if f.endswith(".json")}
                )
                return self.reply(200, {n: job_info(n, 0) for n in names})
            self.reply(404, {"error": "unknown"})
        except FileNotFoundError:
            self.reply(404, {"error": "missing"})
        except Exception as exc:
            self.reply(500, {"error": repr(exc)})

    def do_PUT(self):
        if not self.authed():
            return
        try:
            kind, rest, q = self.route()
            data = self.body()
            if kind != "f":
                return self.reply(404, {"error": "unknown"})
            path = safe(rest)
            if path == root_path():
                return self.reply(400, {"error": "path is the box root"})
            part = path + ".barge-part"
            os.makedirs(os.path.dirname(part), exist_ok=True)
            fd = os.open(part, os.O_WRONLY | os.O_CREAT, 0o644)
            try:
                os.pwrite(fd, data, int(q.get("offset", 0)))
            finally:
                os.close(fd)
            if "total" in q and os.path.getsize(part) > int(q["total"]):
                os.truncate(part, int(q["total"]))
            self.reply(200, {"ok": True, "n": len(data), "part": True})
        except Exception as exc:
            self.reply(500, {"error": repr(exc)})

    def do_POST(self):
        if not self.authed():
            return
        try:
            kind, rest, _ = self.route()
            req = json.loads(self.body() or b"{}")
            if kind == "commit":
                path = safe(req["path"])
                if path == root_path():
                    return self.reply(400, {"error": "path is the box root"})
                part = path + ".barge-part"
                want = str(req.get("sha") or "")
                if not want:
                    return self.reply(400, {"error": "sha required"})
                if not os.path.exists(part):
                    if os.path.exists(path) and want == sha256(path):
                        return self.reply(200, {"ok": True, "size": os.path.getsize(path)})
                    return self.reply(404, {"error": "no upload"})
                got = sha256(part)
                if want and got != want:
                    os.remove(part)
                    return self.reply(422, {"error": "sha256 mismatch", "got": got})
                os.replace(part, path)
                return self.reply(200, {"ok": True, "size": os.path.getsize(path)})
            if kind == "run":
                name = req["name"]
                if "/" in name or name.startswith("."):
                    return self.reply(400, {"error": "bad job name"})
                digest = hashlib.sha256(str(req["cmd"]).encode()).hexdigest()
                lock = lock_job(name)
                try:
                    existing = read_meta(name)
                    if existing is not None:
                        if existing.get("cmd_digest") == digest:
                            return self.reply(
                                200,
                                {
                                    "ok": True,
                                    "pid": existing.get("pid"),
                                    "existing": True,
                                },
                            )
                        return self.reply(409, {"error": "job exists with another command"})
                    meta = {
                        "cmd": req["cmd"],
                        "cmd_digest": digest,
                        "resume": bool(req.get("resume")),
                        "start": time.time(),
                        "boot": BOOTS,
                        "restarts": 0,
                        "box_id": BOX_ID,
                    }
                    pid = launch(name, meta)
                    return self.reply(200, {"ok": True, "pid": pid})
                finally:
                    lock.close()
            if kind == "kill":
                if read_exit(rest) is not None:
                    return self.reply(200, {"ok": True, "already": True})
                job = JOBS.get(rest)
                meta = read_meta(rest)
                pid = job["proc"].pid if job else (meta or {}).get("pid")
                if not pid:
                    return self.reply(404, {"error": "no job"})
                write_exit(rest, -15)
                try:
                    os.killpg(int(pid), 15)
                except ProcessLookupError:
                    pass
                return self.reply(200, {"ok": True})
            if kind == "sh":
                result = subprocess.run(
                    ["bash", "-lc", req["cmd"]],
                    cwd=ROOT,
                    capture_output=True,
                    text=True,
                    timeout=float(req.get("timeout", 50)),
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
                path = safe(rest)
                if path == root_path():
                    return self.reply(400, {"error": "path is the box root"})
                if os.path.isdir(path):
                    shutil.rmtree(path)
                else:
                    for candidate in (path, path + ".barge-part"):
                        if os.path.exists(candidate):
                            os.remove(candidate)
                return self.reply(200, {"ok": True})
            self.reply(404, {"error": "unknown"})
        except subprocess.TimeoutExpired:
            self.reply(504, {"error": "timeout, use run for long commands"})
        except Exception as exc:
            self.reply(500, {"error": repr(exc)})


def launch(name: str, meta: dict) -> int:

    directory = job_dir()
    os.makedirs(directory, exist_ok=True)
    write_meta(name, meta)
    login = "-lc" if SHELL.endswith("bash") else "-c"
    exit_path = f"{directory}/{name}.exit"
    tmp_exit = exit_path + ".tmp"
    wrapped = (
        f"{SHELL} {login} {shlex.quote(meta['cmd'])}; "
        f"echo $? > {shlex.quote(tmp_exit)} && mv {shlex.quote(tmp_exit)} {shlex.quote(exit_path)}"
    )
    log = open(f"{directory}/{name}.log", "ab")
    proc = subprocess.Popen(
        [SHELL, "-c", wrapped],
        cwd=ROOT,
        stdout=log,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    log.close()
    meta["pid"] = proc.pid
    meta["box_id"] = BOX_ID
    write_meta(name, meta)
    JOBS[name] = {"proc": proc, "meta": meta}
    return proc.pid


def read_exit(name: str) -> int | None:
    try:
        return int(open(f"{ROOT}/jobs/{name}.exit").read().strip())
    except Exception:
        return None


def job_info(name: str, tail: int) -> dict:
    job = JOBS.get(name)
    log_path = f"{ROOT}/jobs/{name}.log"
    out: dict = {"name": name}
    try:
        meta = job["meta"] if job else json.load(open(f"{ROOT}/jobs/{name}.json"))
    except Exception:
        meta = None
    if meta is None:
        out.update(running=False, exit=None, unknown=True)
    else:
        code = read_exit(name)
        running = bool(job) and job["proc"].poll() is None
        if not running and not job and code is None and pid_alive(meta.get("pid")):
            running = True
        if not running and code is None and job:
            code = job["proc"].poll()
        out.update(
            running=running,
            exit=None if running else code,
            elapsed=round(time.time() - meta["start"]),
            cmd=meta["cmd"],
            resume=meta.get("resume"),
            restarts=meta.get("restarts", 0),
        )
        if not running and code is None and not pid_alive(meta.get("pid")):
            out["lost"] = True
    if tail and os.path.exists(log_path):
        with open(log_path, "rb") as fh:
            fh.seek(max(0, os.path.getsize(log_path) - tail))
            out["log"] = fh.read().decode("utf8", "replace")
    return out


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
    except Exception:
        return None


def resume_jobs() -> None:
    os.makedirs(f"{ROOT}/jobs", exist_ok=True)
    for filename in sorted(os.listdir(f"{ROOT}/jobs")):
        if not filename.endswith(".json"):
            continue
        name = filename[:-5]
        meta = read_meta(name)
        if meta is None:
            continue
        if meta.get("box_id") and BOX_ID and meta.get("box_id") != BOX_ID:
            continue
        if read_exit(name) is not None:
            continue
        if pid_alive(meta.get("pid")):
            continue
        if meta.get("resume"):
            meta["restarts"] = meta.get("restarts", 0) + 1
            with open(f"{ROOT}/jobs/{name}.log", "ab") as log:
                log.write(f"\n=== box restarted (boot {BOOTS}), resuming job ===\n".encode())
            launch(name, meta)


def main() -> int:
    if not TOKEN:
        print("box agent: BOX_TOKEN is required", flush=True)
        return 2
    os.makedirs(f"{ROOT}/jobs", exist_ok=True)
    write_boots()
    resume_jobs()
    if SETUP and read_exit("setup") is None:
        launch("setup", {"cmd": SETUP, "resume": False, "start": time.time(), "boot": BOOTS})
    print(f"box server on :{PORT} root {ROOT}", flush=True)
    ThreadingHTTPServer(("", PORT), Handler).serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
