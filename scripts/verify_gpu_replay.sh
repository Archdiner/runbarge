#!/usr/bin/env bash
# Exercise the vLLM serve replay against the fake Akash control plane.
#
# Default mode is --dry-run so a bare invocation can never spend money. The
# dry run unsets every live credential, drives the real CLI in process against
# tests/fakes.py and the real barge agent over loopback HTTP, and writes the
# per-step JSON plus a summary into the output directory.
#
# --live talks to the real Akash Console. It needs AKASH_API_KEY and an EXIT
# trap always attempts `barge down` and `barge canary` so a deployment cannot
# leak, recording the Console balance before and after.

set -euo pipefail

DRY_RUN=0
LIVE=0
OUT_DIR="runs/gpu-replay-$(date -u +%Y%m%dT%H%M%SZ)"
GPU=""
MAX_USD_HR="1.0"
BUDGET="1.25"

usage() {
    cat <<'USAGE'
usage: verify_gpu_replay.sh [--dry-run | --live] [--out-dir DIR]
                            [--gpu MODEL] [--max-usd-hr FLOAT] [--budget FLOAT]

  --dry-run          fake Akash, no credentials, no spend (default)
  --live             real Akash; requires AKASH_API_KEY in the environment
  --out-dir DIR      where steps.json and summary.json are written
  --gpu MODEL        comma list of GPU models (default rtx4090 dry, several live)
  --max-usd-hr F     highest price per hour to accept (default 1.0)
  --budget F         hard total in USD for the box (default 1.25)
USAGE
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --dry-run)
            DRY_RUN=1
            shift
            ;;
        --live)
            LIVE=1
            shift
            ;;
        --out-dir)
            [ "$#" -ge 2 ] || { echo "verify_gpu_replay: --out-dir needs a value" >&2; exit 2; }
            OUT_DIR="$2"
            shift 2
            ;;
        --gpu)
            [ "$#" -ge 2 ] || { echo "verify_gpu_replay: --gpu needs a value" >&2; exit 2; }
            GPU="$2"
            shift 2
            ;;
        --max-usd-hr)
            [ "$#" -ge 2 ] || { echo "verify_gpu_replay: --max-usd-hr needs a value" >&2; exit 2; }
            MAX_USD_HR="$2"
            shift 2
            ;;
        --budget)
            [ "$#" -ge 2 ] || { echo "verify_gpu_replay: --budget needs a value" >&2; exit 2; }
            BUDGET="$2"
            shift 2
            ;;
        -h | --help)
            usage
            exit 0
            ;;
        *)
            echo "verify_gpu_replay: unknown flag $1" >&2
            usage >&2
            exit 2
            ;;
    esac
done

if [ "$DRY_RUN" -eq 1 ] && [ "$LIVE" -eq 1 ]; then
    echo "verify_gpu_replay: choose --dry-run or --live, not both" >&2
    exit 2
fi

# Fail safe: a bare invocation is always the dry run.
if [ "$DRY_RUN" -eq 0 ] && [ "$LIVE" -eq 0 ]; then
    DRY_RUN=1
fi

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

if [ -x "$ROOT/.venv/bin/python" ]; then
    PY="$ROOT/.venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
    PY="$(command -v python3)"
else
    PY="$(command -v python)"
fi

mkdir -p "$OUT_DIR"
OUT_DIR="$(cd "$OUT_DIR" && pwd)"

# One mock server for both modes: uploaded to /w and launched as a job.
MOCK_SOURCE="$OUT_DIR/mock_vllm.py"
cat >"$MOCK_SOURCE" <<'MOCKEOF'
#!/usr/bin/env python3
"""Minimal OpenAI-compatible mock vLLM server built on the Python stdlib."""

import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        return

    def reply(self, code, body):
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        route = self.path.split("?", 1)[0]
        if route in ("/health", "/health/"):
            self.reply(200, {"status": "ok", "model": "mock-vllm"})
            return
        if route in ("/v1/models", "/v1/models/"):
            self.reply(200, {"object": "list", "data": [{"id": "mock-vllm"}]})
            return
        self.reply(404, {"error": "not found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        route = self.path.split("?", 1)[0]
        if route != "/v1/completions":
            self.reply(404, {"error": "not found"})
            return
        try:
            request = json.loads(raw or b"{}")
        except ValueError:
            request = {}
        prompt = str(request.get("prompt") or "hello")
        text = "mock-vllm: " + prompt
        self.reply(
            200,
            {
                "id": "cmpl-mock",
                "object": "text_completion",
                "model": "mock-vllm",
                "choices": [
                    {"text": text, "index": 0, "finish_reason": "stop", "logprobs": None}
                ],
                "usage": {
                    "prompt_tokens": len(prompt.split()),
                    "completion_tokens": len(text.split()),
                    "total_tokens": len(prompt.split()) + len(text.split()),
                },
            },
        )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8081)
    args = parser.parse_args()
    ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
MOCKEOF

POLL_CMD="python3 -c 'import json,time,urllib.request as u
for _ in range(120):
    try:
        body=u.urlopen(\"http://127.0.0.1:8081/health\",timeout=1).read().decode()
        print(body)
        break
    except Exception:
        time.sleep(0.25)
else:
    raise SystemExit(\"mock vLLM health never answered\")
req=u.Request(\"http://127.0.0.1:8081/v1/completions\",data=json.dumps({\"prompt\":\"hello\",\"max_tokens\":4}).encode(),headers={\"Content-Type\":\"application/json\"})
print(u.urlopen(req,timeout=5).read().decode())'"

# ---------------------------------------------------------------------------
# Dry run: fake Akash plus the real local agent, no network, no key.
# ---------------------------------------------------------------------------
if [ "$DRY_RUN" -eq 1 ]; then
    unset AKASH_API_KEY 2>/dev/null || true
    unset BARGE_LIVE 2>/dev/null || true
    unset AKASH_CANARY_API_KEY 2>/dev/null || true
    export BARGE_NO_UPDATE_CHECK=1

    if [ -z "$GPU" ]; then
        GPU="rtx4090"
    fi

    echo "verify_gpu_replay: dry run, gpu=$GPU, max_usd_hr=$MAX_USD_HR, budget=$BUDGET"

    PYTHONPATH="$ROOT/src:$ROOT/tests" "$PY" - \
        "$OUT_DIR" "$GPU" "$MAX_USD_HR" "$BUDGET" "$MOCK_SOURCE" "$POLL_CMD" <<'PYEOF'
import contextlib
import hashlib
import io
import json
import shutil
import sys
import tempfile
import traceback
from pathlib import Path

out_dir = Path(sys.argv[1])
gpu = sys.argv[2]
max_usd_hr = float(sys.argv[3])
budget = float(sys.argv[4])
mock_path = Path(sys.argv[5])
poll = sys.argv[6]
out_dir.mkdir(parents=True, exist_ok=True)

from fakes import FakeAkash, FakeClock, make_env
from barge.surfaces.cli import main as cli_main

root = Path(tempfile.mkdtemp(prefix="barge-gpu-replay-"))
clock = FakeClock()
akash = FakeAkash(clock, root)
said = []
env = make_env(root, akash, clock, said)

# Drive the full CLI parser and handlers with one controlled environment.
cli_main.make_env = lambda say, *, env_vars: (env, "AKASH_API_KEY")
cli_main.update_notice = lambda env, env_vars: None

steps = []


def run(name, argv):
    stdout = io.StringIO()
    stderr = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = cli_main.main([*argv, "--json"])
    text = stdout.getvalue()
    try:
        doc = json.loads(text)
    except ValueError:
        steps.append(
            {
                "name": name,
                "exit_code": code,
                "response": {},
                "stdout": text,
                "stderr": stderr.getvalue(),
            }
        )
        raise SystemExit(
            "step %s did not print one JSON document: %r %r"
            % (name, text, stderr.getvalue())
        )
    steps.append({"name": name, "exit_code": code, "response": doc})
    if code != 0:
        raise SystemExit(
            "step %s exited %d: %s"
            % (name, code, json.dumps(doc, sort_keys=True))
        )
    return doc


def require(condition, message):
    if not condition:
        raise SystemExit(message)


try:
    quote = run("quote", ["quote", "--gpu", gpu, "--max-usd-hr", str(max_usd_hr)])
    require(len(quote.get("bids") or []) >= 1, "quote returned no bids")

    up = run(
        "up",
        [
            "up",
            "replay1",
            "--gpu",
            gpu,
            "--hours",
            "1",
            "--max-usd-hr",
            str(max_usd_hr),
            "--budget",
            str(budget),
        ],
    )
    require(up.get("state") == "ready", "up did not reach ready: %s" % json.dumps(up))
    require(bool(up.get("url")), "up returned an empty url")
    require(bool(up.get("boot_id")), "up returned an empty boot_id")

    put = run("put", ["put", "replay1", str(mock_path)])
    require(put.get("path") == "mock_vllm.py", "put landed at the wrong path: %s" % put)

    listing = run("files", ["files", "replay1"])
    names = [entry.get("path") for entry in listing.get("entries") or []]
    require("mock_vllm.py" in names, "files did not list mock_vllm.py: %s" % names)

    run(
        "exec",
        ["exec", "replay1", "serve", "--resume", "python3 mock_vllm.py --port 8081"],
    )

    job = run("job", ["job", "replay1", "serve"])
    require(job.get("state") == "running", "job is not running: %s" % json.dumps(job))

    shell = run("sh", ["sh", "replay1", poll])
    require("mock-vllm" in str(shell.get("out") or ""), "completions did not answer: %s" % shell)

    run("kill", ["kill", "replay1", "serve"])

    fetched = out_dir / "fetched_mock_vllm.py"
    got = run("get", ["get", "replay1", "mock_vllm.py", str(fetched)])
    require(bool(got.get("files")), "get returned no files: %s" % got)
    source_sha = hashlib.sha256(mock_path.read_bytes()).hexdigest()
    fetched_sha = hashlib.sha256(fetched.read_bytes()).hexdigest()
    require(source_sha == fetched_sha, "get checksum mismatch %s != %s" % (source_sha, fetched_sha))

    receipt = run("receipt", ["receipt", "replay1"])

    down = run("down", ["down", "replay1"])
    require(down.get("closed") is True, "down did not confirm closed: %s" % down)
    require(
        down.get("closed_verified") is True,
        "down did not confirm closed_verified: %s" % down,
    )

    canary = run("canary", ["canary"])
    require(canary.get("active") == 0, "canary still sees active deployments: %s" % canary)
    require(canary.get("ours") == 0, "canary still sees ours: %s" % canary)

    summary = {
        "ok": True,
        "dry_run": True,
        "steps": [{"name": step["name"], "ok": step["exit_code"] == 0} for step in steps],
        "active": canary.get("active", 0),
        "ours": canary.get("ours", 0),
        "cost_usd": receipt.get("cost_usd", 0.0),
        "gpu": gpu,
        "box": "replay1",
    }
    (out_dir / "steps.json").write_text(json.dumps(steps, indent=1, sort_keys=True) + "\n")
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=1, sort_keys=True) + "\n")
except BaseException:
    detail = traceback.format_exc()
    (out_dir / "steps.json").write_text(json.dumps(steps, indent=1, sort_keys=True) + "\n")
    (out_dir / "summary.json").write_text(
        json.dumps(
            {
                "ok": False,
                "dry_run": True,
                "steps": [{"name": step["name"], "ok": step["exit_code"] == 0} for step in steps],
                "error": detail,
                "gpu": gpu,
                "box": "replay1",
            },
            indent=1,
            sort_keys=True,
        )
        + "\n"
    )
    sys.stderr.write(detail)
    raise
finally:
    akash.shutdown()
    shutil.rmtree(root, ignore_errors=True)

print("verify_gpu_replay: dry run passed, wrote %s" % (out_dir / "summary.json"))
PYEOF

    exit $?
fi

# ---------------------------------------------------------------------------
# Live run: real Akash CLI, guarded by an EXIT trap.
# ---------------------------------------------------------------------------
if [ -z "${AKASH_API_KEY:-}" ]; then
    echo "verify_gpu_replay: --live needs AKASH_API_KEY in the environment" >&2
    exit 2
fi

unset BARGE_LIVE 2>/dev/null || true
unset AKASH_CANARY_API_KEY 2>/dev/null || true
export BARGE_NO_UPDATE_CHECK=1
export PYTHONPATH="$ROOT/src"

if [ -z "$GPU" ]; then
    GPU="a100,h100,rtx4090,l40s"
fi

BOX="replay1"
CLI=("$PY" -m barge)

echo "verify_gpu_replay: live run, gpu=$GPU, max_usd_hr=$MAX_USD_HR, budget=$BUDGET"

json_get() {
    "$PY" - "$1" "$2" <<'PY'
import json
import sys

try:
    with open(sys.argv[1]) as handle:
        data = json.load(handle)
except (OSError, ValueError):
    print("")
else:
    value = data.get(sys.argv[2], "")
    print("" if value is None else value)
PY
}

json_true() {
    "$PY" - "$1" "$2" <<'PY'
import json
import sys

try:
    with open(sys.argv[1]) as handle:
        data = json.load(handle)
except (OSError, ValueError):
    print("false")
else:
    print("true" if data.get(sys.argv[2]) is True else "false")
PY
}

run_json() {
    local name="$1"
    shift
    echo "== live step: $name =="
    if ! "${CLI[@]}" "$@" --json >"$OUT_DIR/$name.json" 2>"$OUT_DIR/$name.err"; then
        echo "verify_gpu_replay: live step $name failed" >&2
        cat "$OUT_DIR/$name.json" >&2 || true
        cat "$OUT_DIR/$name.err" >&2 || true
        return 1
    fi
}

write_live_summary() {
    local code="$1"
    "$PY" - "$OUT_DIR" "$code" "$BALANCE_BEFORE" "$BOX" "$GPU" <<'PY'
import json
import sys
from pathlib import Path

out_dir = Path(sys.argv[1])
code = int(sys.argv[2])
balance_before = sys.argv[3]
box = sys.argv[4]
gpu = sys.argv[5]


def load(name):
    path = out_dir / name
    try:
        with path.open() as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return {}


canary_before = load("canary-before.json")
canary = load("canary-trap.json") or load("canary.json")
receipt = load("receipt.json")
doctor_after = load("doctor-after.json")
down = load("down.json")
down_trap = load("down-trap.json")

steps = []
for path in sorted(out_dir.glob("*.json")):
    if path.name in ("summary.json", "steps.json"):
        continue
    steps.append(path.stem)

active = canary.get("active")
ours = canary.get("ours")
before_dseqs = {str(x.get("dseq")) for x in (canary_before.get("unexpected") or [])}
after_dseqs = {str(x.get("dseq")) for x in (canary.get("unexpected") or [])}
leaked = sorted(after_dseqs - before_dseqs)
closed_but_active = canary.get("closed_but_active") or []
closed_verified = down.get("closed_verified") is True or down_trap.get("closed_verified") is True
closed = down.get("closed") is True or down_trap.get("closed") is True
ok = (
    code == 0
    and ours == 0
    and not leaked
    and not closed_but_active
    and closed_verified
)

summary = {
    "ok": ok,
    "dry_run": False,
    "steps": [{"name": name} for name in steps],
    "active": active,
    "baseline_foreign_active": len(before_dseqs),
    "leaked_dseqs": leaked,
    "ours": ours,
    "cost_usd": receipt.get("cost_usd", 0.0),
    "balance_before_usd": balance_before if balance_before else None,
    "balance_after_usd": doctor_after.get("balance_usd"),
    "closed": closed,
    "closed_verified": closed_verified,
    "box": box,
    "gpu": gpu,
    "exit_code": code,
}
(out_dir / "summary.json").write_text(json.dumps(summary, indent=1, sort_keys=True) + "\n")
PY
}

on_exit() {
    local code=$?
    trap - EXIT
    set +e
    echo "== live cleanup: down + canary =="
    "${CLI[@]}" down "$BOX" --json >"$OUT_DIR/down-trap.json" 2>"$OUT_DIR/down-trap.err"
    "${CLI[@]}" canary --json >"$OUT_DIR/canary-trap.json" 2>"$OUT_DIR/canary-trap.err"
    "${CLI[@]}" doctor --json >"$OUT_DIR/doctor-after.json" 2>"$OUT_DIR/doctor-after.err"
    write_live_summary "$code"
    set -e
    exit "$code"
}

BALANCE_BEFORE=""
"${CLI[@]}" doctor --json >"$OUT_DIR/doctor-before.json" 2>"$OUT_DIR/doctor-before.err" || true
"${CLI[@]}" canary --json >"$OUT_DIR/canary-before.json" 2>"$OUT_DIR/canary-before.err" || true
BALANCE_BEFORE="$(json_get "$OUT_DIR/doctor-before.json" balance_usd)"
trap on_exit EXIT

run_json quote quote --gpu "$GPU" --cpu 4 --mem 16Gi --disk 20Gi --image "${BARGE_REPLAY_IMAGE:-python:3.12-slim}" --max-usd-hr "$MAX_USD_HR"
run_json up up "$BOX" --gpu "$GPU" --cpu 4 --mem 16Gi --disk 20Gi --image "${BARGE_REPLAY_IMAGE:-python:3.12-slim}" --hours 1 --max-usd-hr "$MAX_USD_HR" --budget "$BUDGET"
run_json put put "$BOX" "$MOCK_SOURCE"
run_json files files "$BOX"
run_json exec exec "$BOX" serve --resume "python3 mock_vllm.py --port 8081"
run_json job job "$BOX" serve

if [ "$(json_get "$OUT_DIR/job.json" state)" != "running" ]; then
    echo "verify_gpu_replay: live job is not running" >&2
    exit 1
fi

run_json sh sh "$BOX" "$POLL_CMD"
if ! grep -q "mock-vllm" "$OUT_DIR/sh.json"; then
    echo "verify_gpu_replay: live completions did not answer" >&2
    exit 1
fi

run_json kill kill "$BOX" serve

FETCHED="$OUT_DIR/fetched_mock_vllm.py"
run_json get get "$BOX" mock_vllm.py "$FETCHED"
if ! "$PY" - "$MOCK_SOURCE" "$FETCHED" <<'PY'
import hashlib
import sys
from pathlib import Path

source = hashlib.sha256(Path(sys.argv[1]).read_bytes()).hexdigest()
fetched = hashlib.sha256(Path(sys.argv[2]).read_bytes()).hexdigest()
print("source sha256:", source)
print("fetched sha256:", fetched)
raise SystemExit(0 if source == fetched else 1)
PY
then
    echo "verify_gpu_replay: live get checksum mismatch" >&2
    exit 1
fi

run_json receipt receipt "$BOX"
run_json down down "$BOX"

if [ "$(json_true "$OUT_DIR/down.json" closed_verified)" != "true" ]; then
    echo "verify_gpu_replay: live down did not confirm closed_verified" >&2
    exit 1
fi

"${CLI[@]}" canary --json >"$OUT_DIR/canary.json" 2>"$OUT_DIR/canary.err" || true
"$PY" - "$OUT_DIR/canary-before.json" "$OUT_DIR/canary.json" <<'PY'
import json
import sys

def load(p):
    try:
        return json.load(open(p))
    except (OSError, ValueError):
        return {}

before = {str(x.get("dseq")) for x in (load(sys.argv[1]).get("unexpected") or [])}
after = load(sys.argv[2])
after_unexp = {str(x.get("dseq")) for x in (after.get("unexpected") or [])}
leaked = sorted(after_unexp - before)
if after.get("ours") != 0:
    raise SystemExit(f"verify_gpu_replay: live canary still sees ours={after.get('ours')}")
if after.get("closed_but_active"):
    raise SystemExit(f"verify_gpu_replay: closed_but_active={after.get('closed_but_active')}")
if leaked:
    raise SystemExit(f"verify_gpu_replay: leaked active deployments={leaked}")
PY

"${CLI[@]}" doctor --json >"$OUT_DIR/doctor-after.json" 2>"$OUT_DIR/doctor-after.err" || true
write_live_summary 0
trap - EXIT
echo "verify_gpu_replay: live run passed, wrote $OUT_DIR/summary.json"
