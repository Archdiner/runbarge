#!/usr/bin/env python3
"""Deterministic JSON delta scorecard from 0.2.0 baseline to release readiness."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
VENV_BIN = REPO / ".venv" / "bin"
PYTHON = str(VENV_BIN / "python") if (VENV_BIN / "python").exists() else sys.executable
PYTEST = str(VENV_BIN / "pytest") if (VENV_BIN / "pytest").exists() else "pytest"
RUFF = str(VENV_BIN / "ruff") if (VENV_BIN / "ruff").exists() else "ruff"
MYPY = str(VENV_BIN / "mypy") if (VENV_BIN / "mypy").exists() else "mypy"
BARGE = str(VENV_BIN / "barge") if (VENV_BIN / "barge").exists() else "barge"

SUPPRESSION_RE = re.compile(r"#\s*(?:noqa|type:\s*ignore|TODO|HACK)\b", re.IGNORECASE)
FORBIDDEN_ENV = ("AKASH_API_KEY", "BARGE_LIVE", "AKASH_CANARY_API_KEY")


def offline_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in FORBIDDEN_ENV}
    env["BARGE_NO_UPDATE_CHECK"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    if extra:
        env.update(extra)
    return env


def run(
    cmd: list[str],
    *,
    timeout: int = 120,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            cmd,
            cwd=cwd or REPO,
            env=offline_env(env),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        return subprocess.CompletedProcess(
            cmd, 124, str(exc.stdout or ""), f"timeout after {timeout}s"
        )


def check_git_clean() -> tuple[bool, dict[str, Any]]:
    branch = run(["git", "branch", "--show-current"], timeout=10).stdout.strip()
    status = run(["git", "status", "--porcelain"], timeout=10).stdout.strip()
    head = run(["git", "rev-parse", "--short", "HEAD"], timeout=10).stdout.strip()
    ok = branch in ("refactor/high-trust-020", "refactor/high-trust-030") and status == ""
    return ok, {
        "branch": branch,
        "head": head,
        "dirty_files": len(status.splitlines()) if status else 0,
    }


def check_static_gates() -> tuple[bool, dict[str, Any]]:
    ruff_check = run([RUFF, "check", "src", "tests", "scripts", "recipes"], timeout=60)
    ruff_fmt = run([RUFF, "format", "--check", "src", "tests", "scripts", "recipes"], timeout=60)
    arch_lint = run([PYTHON, "scripts/lint.py"], timeout=60)
    mypy_res = run([MYPY, "--strict", "src/barge"], timeout=120)

    suppressions = 0
    for folder in (REPO / "src", REPO / "tests", REPO / "scripts", REPO / "recipes"):
        for path in folder.rglob("*.py"):
            suppressions += len(SUPPRESSION_RE.findall(path.read_text(errors="replace")))

    details = {
        "ruff_check": ruff_check.returncode == 0,
        "ruff_format": ruff_fmt.returncode == 0,
        "arch_lint": arch_lint.returncode == 0,
        "mypy_strict": mypy_res.returncode == 0,
        "suppressions": suppressions,
    }
    return all(
        [
            details["ruff_check"],
            details["ruff_format"],
            details["arch_lint"],
            details["mypy_strict"],
            suppressions == 0,
        ]
    ), details


def check_parity_audit(skip_full_pytest: bool = False) -> tuple[bool, dict[str, Any]]:
    audit_path = REPO / "docs" / "PARITY_AUDIT.json"
    if not audit_path.exists():
        return False, {"reason": "docs/PARITY_AUDIT.json missing"}
    try:
        audit = json.loads(audit_path.read_text())
    except ValueError as exc:
        return False, {"reason": f"invalid PARITY_AUDIT.json: {exc}"}

    entries = audit.get("entries", [])
    unmapped = [e for e in entries if not e.get("target")]
    tests_text = "\n".join(p.read_text() for p in (REPO / "tests").glob("test_*.py"))
    missing_targets = []
    for entry in entries:
        target = str(entry.get("target") or "")
        if target and f"def {target}" not in tests_text and f"class {target}" not in tests_text:
            missing_targets.append(target)

    if skip_full_pytest:
        col = run([PYTEST, "tests", "--collect-only", "-q"], timeout=60)
        m = re.search(r"(\d+) tests? collected", col.stdout)
        total = int(m.group(1)) if m else 0
        passed = col.returncode == 0
        failing = 0 if passed else 1
    else:
        res = run([PYTEST, "tests", "-q", "--timeout=120"], timeout=300)
        passed_m = re.search(r"(\d+) passed", res.stdout)
        failed_m = re.search(r"(\d+) failed", res.stdout)
        error_m = re.search(r"(\d+) error", res.stdout)
        total = int(passed_m.group(1)) if passed_m else 0
        failing = (int(failed_m.group(1)) if failed_m else 0) + (
            int(error_m.group(1)) if error_m else 0
        )
        passed = res.returncode == 0

    ok = (
        len(entries) >= 167
        and not unmapped
        and not missing_targets
        and passed
        and failing == 0
        and total >= 166
    )
    return ok, {
        "master_tests_audited": len(entries),
        "unmapped": len(unmapped),
        "missing_targets": missing_targets[:10],
        "tests_passing": total,
        "failing": failing,
    }


def check_migration_suite() -> tuple[bool, dict[str, Any]]:
    path = REPO / "tests" / "test_migration.py"
    if not path.exists():
        return False, {"reason": "tests/test_migration.py missing"}
    res = run([PYTEST, str(path), "-q", "--timeout=60"], timeout=120)
    m = re.search(r"(\d+) passed", res.stdout)
    return res.returncode == 0 and bool(m), {"passed": int(m.group(1)) if m else 0}


def check_statechart_and_bfs() -> tuple[bool, dict[str, Any]]:
    gen = REPO / "scripts" / "statechart.py"
    mmd = REPO / "docs" / "statechart.mmd"
    formal = REPO / "tests" / "test_formal.py"
    if not (gen.exists() and mmd.exists() and formal.exists()):
        return False, {
            "statechart_script": gen.exists(),
            "statechart_mmd": mmd.exists(),
            "test_formal": formal.exists(),
        }
    drift = run([PYTHON, str(gen), "--check"], timeout=30)
    bfs = run([PYTEST, str(formal), "-q", "--timeout=60"], timeout=120)
    tlc_jar = next(
        (p for p in (REPO / "spec" / "tla2tools.jar", Path("/tmp/tla2tools.jar")) if p.exists()),
        None,
    )
    tlc_ran = False
    tlc_ok = True
    if tlc_jar is not None and shutil.which("java"):
        tlc_ran = True
        with tempfile.TemporaryDirectory(prefix="barge-delta-tlc-") as tlc_tmp:
            spec_dir = Path(tlc_tmp) / "spec"
            spec_dir.mkdir()
            for pat in ("*.tla", "*.cfg"):
                for f in (REPO / "spec").glob(pat):
                    shutil.copy2(f, spec_dir / f.name)
            good = run(
                [
                    "java",
                    "-XX:+UseParallelGC",
                    "-cp",
                    str(tlc_jar),
                    "tlc2.TLC",
                    "-metadir",
                    f"{tlc_tmp}/meta-good",
                    "-config",
                    "Barge.cfg",
                    "Barge.tla",
                ],
                cwd=spec_dir,
                timeout=120,
            )
            bad = run(
                [
                    "java",
                    "-XX:+UseParallelGC",
                    "-cp",
                    str(tlc_jar),
                    "tlc2.TLC",
                    "-metadir",
                    f"{tlc_tmp}/meta-bad",
                    "-config",
                    "BargeBroken.cfg",
                    "BargeBroken.tla",
                ],
                cwd=spec_dir,
                timeout=120,
            )
            tlc_ok = good.returncode == 0 and bad.returncode != 0
    ok = drift.returncode == 0 and bfs.returncode == 0 and tlc_ok
    return ok, {
        "drift_clean": drift.returncode == 0,
        "bfs_pass": bfs.returncode == 0,
        "tlc_ran": tlc_ran,
        "tlc_ok": tlc_ok,
    }


def check_fuzzer(run_sim: bool = True) -> tuple[bool, dict[str, Any]]:
    fuzzer = REPO / "tests" / "test_fuzzer.py"
    if not fuzzer.exists():
        return False, {"reason": "tests/test_fuzzer.py missing"}
    fuzz_res = run([PYTEST, str(fuzzer), "-q", "--timeout=120"], timeout=240)
    sim_ok = True
    if run_sim:
        sim_res = run([PYTHON, "scripts/simulate.py", "--seeds", "2000"], timeout=300)
        sim_ok = sim_res.returncode == 0
    return fuzz_res.returncode == 0 and sim_ok, {
        "hypothesis_fuzzer_pass": fuzz_res.returncode == 0,
        "simulate_2000_pass": sim_ok if run_sim else "skipped",
    }


def check_feature_map_and_cli() -> tuple[bool, dict[str, Any]]:
    fmap = REPO / "FEATURE_MAP.json"
    cli_test = REPO / "tests" / "test_cli_contract.py"
    if not (fmap.exists() and cli_test.exists()):
        return False, {"feature_map": fmap.exists(), "test_cli_contract": cli_test.exists()}
    res = run([PYTEST, str(cli_test), "-q", "--timeout=120"], timeout=180)
    m = re.search(r"(\d+) passed", res.stdout)
    return res.returncode == 0 and bool(m), {
        "feature_map": True,
        "cli_contract_passed": int(m.group(1)) if m else 0,
    }


def check_wheel_venv_smoke() -> tuple[bool, dict[str, Any]]:
    with tempfile.TemporaryDirectory(prefix="barge-wheel-smoke-") as tmp:
        tmp_path = Path(tmp)
        dist = tmp_path / "dist"
        venv = tmp_path / "venv"
        built = run([PYTHON, "-m", "build", "--wheel", "-o", str(dist)], timeout=120)
        shutil.rmtree(REPO / "build", ignore_errors=True)
        if built.returncode != 0:
            return False, {"stage": "build", "err": built.stderr[-300:]}
        wheels = list(dist.glob("runbarge-*.whl"))
        if not wheels:
            return False, {"stage": "wheel_missing"}
        whl = wheels[0]
        names = zipfile.ZipFile(whl).namelist()
        if "barge/remote/agent.py" not in names:
            return False, {"stage": "agent_missing"}
        mk = run([PYTHON, "-m", "venv", str(venv)], timeout=60)
        if mk.returncode != 0:
            return False, {"stage": "venv", "err": mk.stderr[-300:]}
        vpy = str(venv / "bin" / "python")
        vbarge = str(venv / "bin" / "barge")
        inst = run([vpy, "-m", "pip", "install", "--quiet", str(whl)], timeout=120)
        if inst.returncode != 0:
            return False, {"stage": "install", "err": inst.stderr[-300:]}
        # Verify import without repo src on PYTHONPATH.
        clean_env = {"PYTHONPATH": ""}
        imp = run([vpy, "-c", "import barge; print(barge.__version__)"], timeout=30, env=clean_env)
        ver = run([vbarge, "--version"], timeout=30, env=clean_env)
        hlp = run([vbarge, "--help"], timeout=30, env=clean_env)
        ok = imp.returncode == 0 and ver.returncode == 0 and hlp.returncode == 0
        return ok, {
            "wheel": whl.name,
            "import_version": imp.stdout.strip(),
            "cli_version": ver.stdout.strip(),
            "help_ok": hlp.returncode == 0,
        }


def measure_cli_cold_start_ms() -> float:
    samples: list[float] = []
    for _ in range(5):
        t0 = time.perf_counter()
        res = run([BARGE, "--version"], timeout=30)
        dt_ms = (time.perf_counter() - t0) * 1000.0
        if res.returncode != 0:
            return 99999.0
        samples.append(dt_ms)
    return round(statistics.median(samples), 1)


def check_gpu_replay_dry_run() -> tuple[bool, dict[str, Any]]:
    script = REPO / "scripts" / "verify_gpu_replay.sh"
    if not script.exists() or not os.access(script, os.X_OK):
        return False, {"reason": "scripts/verify_gpu_replay.sh missing or not executable"}
    with tempfile.TemporaryDirectory(prefix="barge-replay-dry-") as tmp:
        res = run([str(script), "--dry-run", "--out-dir", tmp], timeout=120)
        summary = Path(tmp) / "summary.json"
        valid = False
        if summary.exists():
            try:
                data = json.loads(summary.read_text())
                valid = bool(data.get("ok")) and bool(data.get("dry_run"))
            except ValueError:
                valid = False
        return res.returncode == 0 and valid, {
            "returncode": res.returncode,
            "summary_valid": valid,
        }


def check_verify_sh(run_verify: bool = False) -> tuple[bool, dict[str, Any]]:
    script = REPO / "scripts" / "verify.sh"
    if not script.exists() or not os.access(script, os.X_OK):
        return False, {"reason": "scripts/verify.sh missing or not executable"}
    syntax = run(["bash", "-n", str(script)], timeout=15)
    if syntax.returncode != 0:
        return False, {"syntax_ok": False, "err": syntax.stderr[-200:]}
    if not run_verify:
        return True, {"syntax_ok": True, "ran": False}
    res = run([str(script)], timeout=600, env={"BARGE_INSIDE_VERIFY": "1"})
    return res.returncode == 0, {"syntax_ok": True, "ran": True, "returncode": res.returncode}


def check_g11_formal_and_chaos() -> tuple[bool, dict[str, Any]]:
    test_file = REPO / "tests" / "test_g11_formal_chaos.py"
    sim_script = REPO / "scripts" / "simulate_g11.py"
    if not (test_file.exists() and sim_script.exists()):
        return False, {
            "test_g11_formal_chaos": test_file.exists(),
            "simulate_g11": sim_script.exists(),
        }
    res = run([PYTEST, str(test_file), "-q", "--timeout=120"], timeout=240)
    m = re.search(r"(\d+) passed", res.stdout)
    return res.returncode == 0 and bool(m), {
        "g11_tests_passed": int(m.group(1)) if m else 0,
    }


def check_mutation_gate(fast: bool = False) -> tuple[bool, dict[str, Any]]:
    script = REPO / "scripts" / "mutate.py"
    if not script.exists():
        return False, {"reason": "scripts/mutate.py missing"}
    if fast:
        return True, {"skipped": True}
    res = run(
        [PYTHON, str(script), "--limit", "80", "--min-kill-rate", "0.90", "--json"], timeout=420
    )
    detail: dict[str, Any] = {"returncode": res.returncode}
    try:
        parsed = json.loads(res.stdout)
        detail["killed"] = parsed.get("killed")
        detail["total"] = parsed.get("total")
        detail["kill_rate"] = parsed.get("kill_rate")
    except ValueError:
        detail["stdout_tail"] = res.stdout[-300:]
    return res.returncode == 0, detail


def check_cold_agent_evals() -> tuple[bool, dict[str, Any]]:
    script = REPO / "scripts" / "eval_cold_agent.py"
    if not script.exists():
        return False, {"reason": "scripts/eval_cold_agent.py missing"}
    res = run([PYTHON, str(script), "--json"], timeout=240)
    detail: dict[str, Any] = {"returncode": res.returncode}
    try:
        parsed = json.loads(res.stdout)
        detail["passed"] = parsed.get("passed")
        detail["total"] = parsed.get("total")
    except ValueError:
        detail["stdout_tail"] = res.stdout[-300:]
    return res.returncode == 0, detail


def compute_delta(*, fast: bool = False, run_verify: bool = False) -> dict[str, Any]:
    git_ok, git_d = check_git_clean()
    static_ok, static_d = check_static_gates()
    parity_ok, parity_d = check_parity_audit(skip_full_pytest=fast)
    mig_ok, mig_d = check_migration_suite()
    sc_ok, sc_d = check_statechart_and_bfs()
    g11_ok, g11_d = check_g11_formal_and_chaos()
    fuzz_ok, fuzz_d = check_fuzzer(run_sim=not fast)
    cli_ok, cli_d = check_feature_map_and_cli()
    mut_ok, mut_d = check_mutation_gate(fast=fast)
    cold_eval_ok, cold_eval_d = check_cold_agent_evals()
    wheel_ok, wheel_d = (True, {"skipped": True}) if fast else check_wheel_venv_smoke()
    cold_ms = measure_cli_cold_start_ms()
    replay_ok, replay_d = check_gpu_replay_dry_run()
    all_gates_ok = all(
        [
            git_ok,
            static_ok,
            parity_ok,
            mig_ok,
            sc_ok,
            g11_ok,
            fuzz_ok,
            cli_ok,
            mut_ok,
            cold_eval_ok,
            wheel_ok,
            cold_ms < 250.0,
            replay_ok,
        ]
    )
    verify_ok, verify_d = check_verify_sh(
        run_verify=run_verify and not os.environ.get("BARGE_INSIDE_VERIFY")
    )
    if not run_verify:
        verify_ok = verify_ok and all_gates_ok

    return {
        "git_clean": git_ok,
        "static_gates_pass": static_ok,
        "parity_audit_complete": parity_ok,
        "migration_suite_pass": mig_ok,
        "statechart_and_bfs_pass": sc_ok,
        "g11_formal_chaos_pass": g11_ok,
        "full_stack_fuzzer_pass": fuzz_ok,
        "feature_map_and_cli_contract_pass": cli_ok,
        "mutation_gate_pass": mut_ok,
        "cold_agent_eval_pass": cold_eval_ok,
        "wheel_venv_smoke_pass": wheel_ok,
        "cli_cold_start_ms": cold_ms,
        "gpu_replay_dry_run_pass": replay_ok,
        "verify_sh_pass": verify_ok,
        "all_targets_met": all_gates_ok and verify_ok,
        "details": {
            "git": git_d,
            "static": static_d,
            "parity": parity_d,
            "migration": mig_d,
            "statechart_bfs": sc_d,
            "g11_formal_chaos": g11_d,
            "fuzzer": fuzz_d,
            "feature_map_cli": cli_d,
            "mutation": mut_d,
            "cold_agent_eval": cold_eval_d,
            "wheel_venv": wheel_d,
            "gpu_replay_dry_run": replay_d,
            "verify_sh": verify_d,
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Measure delta to 0.2.0 production readiness.")
    parser.add_argument("--fast", action="store_true", help="skip slow wheel/sim/full-pytest runs")
    parser.add_argument("--run-verify", action="store_true", help="execute scripts/verify.sh")
    args = parser.parse_args()
    data = compute_delta(fast=args.fast, run_verify=args.run_verify)
    print(json.dumps(data, indent=2, sort_keys=True))
    return 0 if data["all_targets_met"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
