#!/usr/bin/env bash
# Run every canonical gate in order. Offline by construction: no Akash key,
# no live tests, no update checks. A failure stops the run at that gate.

set -euo pipefail

unset AKASH_API_KEY 2>/dev/null || true
unset BARGE_LIVE 2>/dev/null || true
unset AKASH_CANARY_API_KEY 2>/dev/null || true
export BARGE_NO_UPDATE_CHECK=1

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

VENV_BIN="$ROOT/.venv/bin"
if [ -x "$VENV_BIN/python" ]; then
    export PATH="$VENV_BIN:$PATH"
    PY="$VENV_BIN/python"
elif command -v python3 >/dev/null 2>&1; then
    PY="$(command -v python3)"
else
    PY="$(command -v python)"
fi

if [ -z "${PY:-}" ]; then
    echo "verify: no python interpreter found" >&2
    exit 2
fi

WORK="$(mktemp -d "${TMPDIR:-/tmp}/barge-verify.XXXXXX")"
cleanup() {
    rm -rf "$WORK"
}
trap cleanup EXIT

section() {
    printf '\n============================ %s ============================\n' "$1"
}

section "1/14 ruff check"
ruff check src tests scripts recipes

section "2/14 ruff format check"
ruff format --check src tests scripts recipes

section "3/14 architectural lint"
"$PY" scripts/lint.py

section "4/14 mypy strict"
mypy --strict src/barge

section "5/14 statechart drift"
if [ -f "$ROOT/scripts/statechart.py" ]; then
    "$PY" scripts/statechart.py --check
else
    echo "scripts/statechart.py not present, skipping"
fi

section "6/14 feature map drift"
if [ -f "$ROOT/scripts/feature_map.py" ]; then
    "$PY" scripts/feature_map.py --check
else
    echo "scripts/feature_map.py not present, skipping"
fi

section "7/14 pytest"
PYTEST_XML="$WORK/pytest.xml"
pytest tests -v --timeout=120 --junitxml="$PYTEST_XML"
"$PY" - "$PYTEST_XML" <<'PY'
import sys
import xml.etree.ElementTree as ET

root = ET.parse(sys.argv[1]).getroot()
suites = [root] if root.tag == "testsuite" else root.findall("testsuite")
failures = sum(int(suite.get("failures") or 0) for suite in suites)
errors = sum(int(suite.get("errors") or 0) for suite in suites)
if failures or errors:
    raise SystemExit("pytest reported %d failure(s) and %d error(s)" % (failures, errors))
unexpected = []
for case in root.iter("testcase"):
    if case.find("skipped") is None:
        continue
    where = " ".join(
        [case.get("file") or "", case.get("classname") or "", case.get("name") or ""]
    ).strip()
    if "test_live_contract" not in where:
        unexpected.append(where)
if unexpected:
    raise SystemExit("unexpected skip(s): %s" % ", ".join(unexpected))
print("pytest: 0 failures, only test_live_contract.py may skip")
PY

section "8/14 lifecycle simulator"
"$PY" scripts/simulate.py --seeds 2000

section "9/14 G11 chaos simulator"
"$PY" scripts/simulate_g11.py --seeds 5000

section "10/14 TLC"
JAR=""
if [ -f /tmp/tla2tools.jar ]; then
    JAR="/tmp/tla2tools.jar"
elif [ -f "$ROOT/spec/tla2tools.jar" ]; then
    JAR="$ROOT/spec/tla2tools.jar"
fi
if command -v java >/dev/null 2>&1 && [ -n "$JAR" ]; then
    SPEC_WORK="$WORK/spec"
    mkdir -p "$SPEC_WORK"
    cp "$ROOT/spec/"*.tla "$ROOT/spec/"*.cfg "$SPEC_WORK/"
    echo "Barge.tla must pass"
    (
        cd "$SPEC_WORK"
        java -XX:+UseParallelGC -cp "$JAR" tlc2.TLC -metadir "$WORK/tlc-barge" -config Barge.cfg Barge.tla
    )
    echo "BargeBroken.tla must fail"
    if (
        cd "$SPEC_WORK"
        java -XX:+UseParallelGC -cp "$JAR" tlc2.TLC -metadir "$WORK/tlc-barge-broken" -config BargeBroken.cfg BargeBroken.tla
    ); then
        echo "broken model passed, so the property is vacuous" >&2
        exit 1
    fi
    echo "BargeG11.tla must pass"
    (
        cd "$SPEC_WORK"
        java -XX:+UseParallelGC -cp "$JAR" tlc2.TLC -metadir "$WORK/tlc-g11" -config BargeG11.cfg BargeG11.tla
    )
    echo "BargeG11Broken.tla must fail"
    if (
        cd "$SPEC_WORK"
        java -XX:+UseParallelGC -cp "$JAR" tlc2.TLC -metadir "$WORK/tlc-g11-broken" -config BargeG11Broken.cfg BargeG11Broken.tla
    ); then
        echo "broken G11 model passed, so the property is vacuous" >&2
        exit 1
    fi
else
    echo "java or tla2tools.jar not available, skipping TLC"
fi

section "11/14 AST mutation gate"
"$PY" scripts/mutate.py --limit 80 --min-kill-rate 0.90

section "12/14 offline cold-agent evals"
"$PY" scripts/eval_cold_agent.py

section "13/14 wheel venv smoke and CLI cold start"
PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}" "$PY" -c '
import scripts.delta as delta

ok, detail = delta.check_wheel_venv_smoke()
print("wheel venv smoke:", ok, detail)
if not ok:
    raise SystemExit(1)
cold_ms = delta.measure_cli_cold_start_ms()
print("cli cold start ms:", cold_ms)
if cold_ms >= 250.0:
    raise SystemExit("cli cold start is %s ms, over the 250 ms limit" % cold_ms)
'

section "14/14 GPU replay dry run"
"$ROOT/scripts/verify_gpu_replay.sh" --dry-run --out-dir "$WORK/gpu-replay"

section "verify: all 14 gates passed"
