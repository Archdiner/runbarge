#!/usr/bin/env python3
"""Measure how far a barge checkout is from the release gate."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

TARGET_TESTS = 167


def run(
    cmd: list[str], cwd: Path, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=600)


def python() -> str:
    return sys.executable


def measure(repo: Path, target_tests: int, profile: str) -> dict[str, object]:
    src = repo / "src"
    env = {**os.environ, "PYTHONPATH": f"{src}:{repo / 'tests'}"}
    out: dict[str, object] = {"repo": str(repo)}

    imported = run([python(), "-c", "import barge; print(barge.__version__)"], repo, env)
    out["import"] = imported.returncode == 0
    out["version"] = imported.stdout.strip() if imported.returncode == 0 else ""

    tests = run([python(), "-m", "unittest", "discover", "-s", "tests"], repo, env)
    found = re.search(r"Ran (\d+) tests?", tests.stderr + tests.stdout)
    out["tests_ran"] = int(found.group(1)) if found else 0
    out["tests_pass"] = tests.returncode == 0
    out["tests_target"] = target_tests

    ruff = shutil.which("ruff") or str(repo / ".venv" / "bin" / "ruff")
    lint = run([ruff, "check", "src", "tests", "scripts"], repo) if Path(ruff).exists() else None
    out["lint_errors"] = (
        len(re.findall(r"^[A-Z]\d+ ", lint.stdout, re.M)) if lint is not None else -1
    )
    out["lint_pass"] = out["lint_errors"] == 0

    suppressions = 0
    pattern = re.compile(r"#\s*(noqa|type:\s*ignore|TODO|HACK)")
    for base in (repo / "src", repo / "tests", repo / "scripts"):
        for path in base.rglob("*.py"):
            suppressions += len(pattern.findall(path.read_text(errors="replace")))
    out["suppressions"] = suppressions

    legacy = [name for name in ("core", "box") if (src / "barge" / name).exists()]
    modern = [name for name in ("kernel", "remote") if (src / "barge" / name).exists()]
    out["duplicate_modules"] = bool(legacy and modern)
    out["legacy_dirs"] = legacy

    behind = -1
    if (repo / ".git").exists() or (repo / ".git").is_file():
        gap = run(["git", "rev-list", "--count", "HEAD..master"], repo)
        if gap.returncode == 0:
            behind = int(gap.stdout.strip() or 0)
    out["behind_master"] = behind

    checks = {
        "import": out["import"],
        "tests": out["tests_pass"] and out["tests_ran"] >= target_tests,
        "lint": out["lint_pass"],
    }
    if profile == "parity":
        checks.update(
            {
                "suppressions": out["suppressions"] == 0,
                "single_tree": not out["duplicate_modules"],
                "up_to_date": behind == 0,
            }
        )
    out["checks"] = checks
    out["ready"] = all(checks.values())
    return out


def table(data: dict[str, object]) -> str:
    rows = [
        ("import", "yes" if data["import"] else "no", "yes"),
        ("version", str(data["version"]), "0.1.x line"),
        (
            "tests",
            f"{data['tests_ran']} run, {'pass' if data['tests_pass'] else 'fail'}",
            f">= {data['tests_target']} pass",
        ),
        ("lint", str(data["lint_errors"]), "0 errors"),
        ("suppressions", str(data["suppressions"]), "0"),
        ("legacy dirs", ",".join(data["legacy_dirs"]) or "none", "none beside kernel/remote"),
        ("behind master", str(data["behind_master"]), "0"),
        ("ready", "yes" if data["ready"] else "no", "yes"),
    ]
    width = max(len(row[0]) for row in rows)
    lines = [f"{'metric'.ljust(width)}  {'current':<24}  target"]
    for name, current, target in rows:
        lines.append(f"{name.ljust(width)}  {current:<24}  {target}")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("repo", nargs="?", default=".")
    parser.add_argument("--target-tests", type=int, default=TARGET_TESTS)
    parser.add_argument("--profile", choices=("release", "parity"), default="release")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    data = measure(Path(args.repo).resolve(), args.target_tests, args.profile)
    if args.json:
        print(json.dumps(data, indent=1, sort_keys=True))
    else:
        print(table(data))
    return 0 if data["ready"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
