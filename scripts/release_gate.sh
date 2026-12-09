#!/usr/bin/env bash
# Build the wheel, install it clean, and prove the CLI still works.
# --live adds one capped CPU run. The key stays in the environment.
set -euo pipefail

cd "$(dirname "$0")/.."
root=$(pwd)
work=$(mktemp -d)
trap 'rm -rf "$work" "$root/dist" "$root/build"' EXIT

rm -rf dist build
uv build >/dev/null

uv venv --python 3.12 "$work/venv" >/dev/null
VIRTUAL_ENV="$work/venv" uv pip install dist/*.whl >/dev/null

"$work/venv/bin/barge" --version
"$work/venv/bin/barge" --help >/dev/null
PYTHONPATH= "$work/venv/bin/python" - <<'PY'
from pathlib import Path
import barge

agent = next(Path(barge.__file__).parent.rglob("agent.py"), None)
assert agent is not None, "wheel is missing the box agent"
assert agent.stat().st_size > 1000, agent
print(f"wheel ok: {barge.__version__}, agent {agent.relative_to(Path(barge.__file__).parent)}")
PY

if [ "${1:-}" = "--live" ]; then
  : "${AKASH_API_KEY:?--live needs AKASH_API_KEY}"
  state=$(mktemp -d)
  BARGE_STATE_DIR="$state" "$work/venv/bin/barge" run \
    --gpus 0 --image python:3.12-slim --hours 1 --max-usd-hr 0.05 \
    --persist 1Gi --json -- python -c "print('release-gate')"
  BARGE_STATE_DIR="$state" "$work/venv/bin/barge" ls
  rm -rf "$state"
fi
