"""AST mutation testing gate for barge.kernel and barge.store.

Copies ``src/`` into an isolated temporary directory so the working tree is
never modified, generates deterministic semantic mutants across target modules,
and runs the targeted offline pytest suite in parallel.
"""

from __future__ import annotations

import argparse
import ast
import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
TESTS_DIR = REPO_ROOT / "tests"

TARGET_MODULES: tuple[str, ...] = (
    "barge/kernel/state.py",
    "barge/kernel/accounting.py",
    "barge/kernel/decisions.py",
    "barge/kernel/failover.py",
    "barge/kernel/checkpoint.py",
    "barge/kernel/tags.py",
    "barge/kernel/inventory.py",
    "barge/kernel/presets.py",
    "barge/store/db.py",
    "barge/store/open.py",
)

PYTEST_FILES: tuple[str, ...] = (
    "tests/test_mutation_killers.py",
    "tests/test_kernel.py",
    "tests/test_ranking.py",
    "tests/test_store.py",
    "tests/test_migration.py",
    "tests/test_checkpoint_sync.py",
    "tests/test_formal.py",
    "tests/test_watcher_usability.py",
    "tests/test_durable_failover.py",
    "tests/test_redteam_lifecycle.py",
    "tests/test_redteam_r2_money_state.py",
    "tests/test_redteam_r2_remote.py",
    "tests/test_redteam_r3.py",
)

_CMP_FLIP: dict[type[ast.cmpop], type[ast.cmpop]] = {
    ast.Lt: ast.LtE,
    ast.LtE: ast.Lt,
    ast.Gt: ast.GtE,
    ast.GtE: ast.Gt,
    ast.Eq: ast.NotEq,
    ast.NotEq: ast.Eq,
    ast.Is: ast.IsNot,
    ast.IsNot: ast.Is,
    ast.In: ast.NotIn,
    ast.NotIn: ast.In,
}

_CMP_LABEL: dict[type[ast.cmpop], str] = {
    ast.Lt: "<",
    ast.LtE: "<=",
    ast.Gt: ">",
    ast.GtE: ">=",
    ast.Eq: "==",
    ast.NotEq: "!=",
    ast.Is: "is",
    ast.IsNot: "is not",
    ast.In: "in",
    ast.NotIn: "not in",
}

_STR_METHODS = frozenset(
    {"replace", "strip", "lstrip", "rstrip", "lower", "upper", "decode", "format", "join"}
)

_WORKER_SRC_DIR: Path | None = None
_WORKER_ORIGINALS: dict[str, str] = {}
_WORKER_TEST_ARGS: tuple[str, ...] = ()
_WORKER_TIMEOUT_S: int = 120


@dataclass(frozen=True)
class Mutant:
    rel_path: str
    lineno: int
    col_offset: int
    kind: str
    description: str
    site_index: int

    @property
    def label(self) -> str:
        return f"src/{self.rel_path}:{self.lineno}:{self.description}"


@dataclass(frozen=True)
class MutantOutcome:
    mutant: Mutant
    killed: bool
    elapsed_s: float
    detail: str


@dataclass
class _Site:
    lineno: int
    col_offset: int
    kind: str
    description: str
    mutate: Callable[[], None]


def _is_type_checking_guard(node: ast.If) -> bool:
    test = node.test
    if isinstance(test, ast.Name):
        return test.id == "TYPE_CHECKING"
    if isinstance(test, ast.Attribute):
        return test.attr == "TYPE_CHECKING"
    return False


def _collect_str_names(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and isinstance(stmt.value, (ast.Constant, ast.JoinedStr)):
            if isinstance(stmt.value, ast.Constant) and not isinstance(stmt.value.value, str):
                continue
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    names.add(target.id)
        elif (
            isinstance(stmt, ast.AnnAssign)
            and stmt.value is not None
            and isinstance(stmt.target, ast.Name)
            and (
                isinstance(stmt.value, ast.JoinedStr)
                or (isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str))
            )
        ):
            names.add(stmt.target.id)
    return names


def _is_str_expr(node: ast.expr, str_names: set[str]) -> bool:
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str)
    if isinstance(node, ast.JoinedStr):
        return True
    if isinstance(node, ast.Name):
        return node.id in str_names
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Name) and node.func.id == "str":
            return True
        if isinstance(node.func, ast.Attribute) and node.func.attr in _STR_METHODS:
            return True
    if isinstance(node, ast.BinOp):
        if isinstance(node.op, ast.Add):
            return _is_str_expr(node.left, str_names) or _is_str_expr(node.right, str_names)
        if isinstance(node.op, ast.Mod):
            return _is_str_expr(node.left, str_names)
    return False


def _is_cosmetic_return(stmt: ast.stmt) -> bool:
    return (
        isinstance(stmt, ast.Return)
        and stmt.value is not None
        and isinstance(stmt.value, ast.JoinedStr)
    )


def _iter_sites(tree: ast.Module) -> Iterator[_Site]:
    str_names = _collect_str_names(tree)

    def walk_expr(node: ast.expr, *, in_return: bool, in_condition: bool) -> Iterator[_Site]:
        if isinstance(node, ast.JoinedStr):
            return
        if isinstance(node, ast.Constant) and isinstance(node.value, bool):
            if in_return or in_condition:
                val = node.value

                def flip_bool(target: ast.Constant = node, flipped: bool = not val) -> None:
                    target.value = flipped

                yield _Site(
                    lineno=node.lineno,
                    col_offset=node.col_offset,
                    kind="bool",
                    description=f"flip {val} -> {not val}",
                    mutate=flip_bool,
                )
            return

        if isinstance(node, ast.Compare):
            for idx, op in enumerate(node.ops):
                flipped_cls = _CMP_FLIP.get(type(op))
                if flipped_cls is not None:
                    old_lbl = _CMP_LABEL[type(op)]
                    new_lbl = _CMP_LABEL[flipped_cls]

                    def flip_cmp(
                        target: ast.Compare = node,
                        op_idx: int = idx,
                        new_op: type[ast.cmpop] = flipped_cls,
                    ) -> None:
                        target.ops[op_idx] = new_op()

                    yield _Site(
                        lineno=node.lineno,
                        col_offset=node.col_offset + idx,
                        kind="compare",
                        description=f"flip {old_lbl} -> {new_lbl}",
                        mutate=flip_cmp,
                    )

        elif isinstance(node, ast.BoolOp):
            if isinstance(node.op, ast.And):

                def to_or(target: ast.BoolOp = node) -> None:
                    target.op = ast.Or()

                yield _Site(
                    lineno=node.lineno,
                    col_offset=node.col_offset,
                    kind="boolop",
                    description="flip and -> or",
                    mutate=to_or,
                )
            elif isinstance(node.op, ast.Or):

                def to_and(target: ast.BoolOp = node) -> None:
                    target.op = ast.And()

                yield _Site(
                    lineno=node.lineno,
                    col_offset=node.col_offset,
                    kind="boolop",
                    description="flip or -> and",
                    mutate=to_and,
                )

        elif isinstance(node, ast.BinOp):
            if isinstance(node.op, ast.Add) and not (
                _is_str_expr(node.left, str_names) or _is_str_expr(node.right, str_names)
            ):

                def to_sub(target: ast.BinOp = node) -> None:
                    target.op = ast.Sub()

                yield _Site(
                    lineno=node.lineno,
                    col_offset=node.col_offset,
                    kind="arith",
                    description="flip + -> -",
                    mutate=to_sub,
                )
            elif isinstance(node.op, ast.Sub):

                def to_add(target: ast.BinOp = node) -> None:
                    target.op = ast.Add()

                yield _Site(
                    lineno=node.lineno,
                    col_offset=node.col_offset,
                    kind="arith",
                    description="flip - -> +",
                    mutate=to_add,
                )

        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in ("max", "min")
        ):
            old_fn = node.func.id
            new_fn = "min" if old_fn == "max" else "max"

            def flip_minmax(fn_node: ast.Name = node.func, target_name: str = new_fn) -> None:
                fn_node.id = target_name

            yield _Site(
                lineno=node.lineno,
                col_offset=node.col_offset,
                kind="minmax",
                description=f"flip {old_fn} -> {new_fn}",
                mutate=flip_minmax,
            )

        if isinstance(node, ast.IfExp):
            yield from walk_expr(node.test, in_return=in_return, in_condition=True)
            yield from walk_expr(node.body, in_return=in_return, in_condition=in_condition)
            yield from walk_expr(node.orelse, in_return=in_return, in_condition=in_condition)
            return

        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.expr):
                yield from walk_expr(child, in_return=in_return, in_condition=in_condition)

    def walk_stmt_list(stmts: list[ast.stmt]) -> Iterator[_Site]:
        for idx, stmt in enumerate(stmts):
            if isinstance(stmt, ast.If):
                if _is_type_checking_guard(stmt):
                    continue
                if (
                    not stmt.orelse
                    and len(stmt.body) == 1
                    and isinstance(stmt.body[0], (ast.Return, ast.Raise, ast.Continue))
                    and not _is_cosmetic_return(stmt.body[0])
                ):
                    guard_kind = type(stmt.body[0]).__name__.lower()

                    def delete_guard(container: list[ast.stmt] = stmts, pos: int = idx) -> None:
                        orig = container[pos]
                        container[pos] = ast.Pass(
                            lineno=orig.lineno,
                            col_offset=orig.col_offset,
                        )

                    yield _Site(
                        lineno=stmt.lineno,
                        col_offset=stmt.col_offset,
                        kind="guard",
                        description=f"delete {guard_kind} guard",
                        mutate=delete_guard,
                    )
                yield from walk_expr(stmt.test, in_return=False, in_condition=True)
                yield from walk_stmt_list(stmt.body)
                yield from walk_stmt_list(stmt.orelse)
                continue

            if isinstance(stmt, ast.While):
                yield from walk_expr(stmt.test, in_return=False, in_condition=True)
                yield from walk_stmt_list(stmt.body)
                yield from walk_stmt_list(stmt.orelse)
                continue

            if isinstance(stmt, ast.Return):
                if stmt.value is not None and not _is_cosmetic_return(stmt):
                    yield from walk_expr(stmt.value, in_return=True, in_condition=False)
                continue

            if isinstance(stmt, ast.Raise):
                continue

            if isinstance(stmt, ast.Assert):
                yield from walk_expr(stmt.test, in_return=False, in_condition=True)
                continue

            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                yield from walk_stmt_list(stmt.body)
                continue

            if isinstance(stmt, (ast.For, ast.AsyncFor)):
                yield from walk_expr(stmt.iter, in_return=False, in_condition=False)
                yield from walk_stmt_list(stmt.body)
                yield from walk_stmt_list(stmt.orelse)
                continue

            if isinstance(stmt, (ast.With, ast.AsyncWith)):
                for item in stmt.items:
                    yield from walk_expr(item.context_expr, in_return=False, in_condition=False)
                yield from walk_stmt_list(stmt.body)
                continue

            if isinstance(stmt, ast.Try):
                yield from walk_stmt_list(stmt.body)
                for handler in stmt.handlers:
                    yield from walk_stmt_list(handler.body)
                yield from walk_stmt_list(stmt.orelse)
                yield from walk_stmt_list(stmt.finalbody)
                continue

            if isinstance(stmt, ast.AnnAssign):
                if stmt.value is not None:
                    yield from walk_expr(stmt.value, in_return=False, in_condition=False)
                continue

            for child in ast.iter_child_nodes(stmt):
                if isinstance(child, ast.expr):
                    yield from walk_expr(child, in_return=False, in_condition=False)

    yield from walk_stmt_list(tree.body)


def discover_mutants(src_dir: Path, modules: Sequence[str] = TARGET_MODULES) -> list[Mutant]:
    mutants: list[Mutant] = []
    for rel_path in modules:
        source = (src_dir / rel_path).read_text(encoding="utf-8")
        tree = ast.parse(source, filename=rel_path)
        for site_idx, site in enumerate(_iter_sites(tree)):
            mutants.append(
                Mutant(
                    rel_path=rel_path,
                    lineno=site.lineno,
                    col_offset=site.col_offset,
                    kind=site.kind,
                    description=site.description,
                    site_index=site_idx,
                )
            )
    return mutants


def apply_mutant(source: str, rel_path: str, site_index: int) -> str:
    tree = ast.parse(source, filename=rel_path)
    for idx, site in enumerate(_iter_sites(tree)):
        if idx == site_index:
            site.mutate()
            ast.fix_missing_locations(tree)
            mutated = ast.unparse(tree)
            ast.parse(mutated, filename=rel_path)
            return mutated
    raise RuntimeError(f"mutant site {site_index} not found in {rel_path}")


def sample_mutants(mutants: Sequence[Mutant], limit: int) -> list[Mutant]:
    if limit <= 0 or limit >= len(mutants):
        return list(mutants)
    by_file: dict[str, list[Mutant]] = {}
    for mutant in mutants:
        by_file.setdefault(mutant.rel_path, []).append(mutant)
    modules = list(by_file.keys())
    total = len(mutants)

    counts: dict[str, int] = {}
    min_each = 2 if limit >= len(modules) * 2 else (1 if limit >= len(modules) else 0)
    for mod in modules:
        counts[mod] = min(len(by_file[mod]), min_each)

    assigned = sum(counts.values())
    remaining = limit - assigned
    if remaining > 0:
        capacities = {mod: len(by_file[mod]) - counts[mod] for mod in modules}
        cap_total = sum(capacities.values())
        quotas = {
            mod: (remaining * capacities[mod] / cap_total) if cap_total > 0 else 0.0
            for mod in modules
        }
        for mod in modules:
            add = min(capacities[mod], int(quotas[mod]))
            counts[mod] += add
        leftover = limit - sum(counts.values())
        if leftover > 0:
            ranked = sorted(
                modules,
                key=lambda m: (quotas[m] - int(quotas[m]), len(by_file[m]) / total),
                reverse=True,
            )
            for mod in ranked:
                if leftover == 0:
                    break
                if counts[mod] < len(by_file[mod]):
                    counts[mod] += 1
                    leftover -= 1

    chosen: list[Mutant] = []
    for mod in modules:
        pool = by_file[mod]
        k = counts[mod]
        if k <= 0:
            continue
        if k >= len(pool):
            chosen.extend(pool)
            continue
        for i in range(k):
            idx = (i * len(pool) + len(pool) // (2 * k)) // k
            if idx >= len(pool):
                idx = len(pool) - 1
            chosen.append(pool[idx])
    return chosen


def _copy_src_tree(src: Path, dst: Path) -> None:
    shutil.copytree(
        src,
        dst,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".DS_Store"),
    )


def _init_worker(
    temp_root: str,
    originals: dict[str, str],
    test_args: tuple[str, ...],
    timeout_s: int,
) -> None:
    global _WORKER_SRC_DIR, _WORKER_ORIGINALS, _WORKER_TEST_ARGS, _WORKER_TIMEOUT_S
    worker_dir = Path(temp_root) / f"worker-{os.getpid()}"
    worker_src = worker_dir / "src"
    _copy_src_tree(SRC_DIR, worker_src)
    _WORKER_SRC_DIR = worker_src
    _WORKER_ORIGINALS = copy.deepcopy(originals)
    _WORKER_TEST_ARGS = test_args
    _WORKER_TIMEOUT_S = timeout_s


def _offline_env(mutant_src: Path) -> dict[str, str]:
    env = dict(os.environ)
    for key in ("AKASH_API_KEY", "BARGE_LIVE", "AKASH_CANARY_API_KEY"):
        env.pop(key, None)
    env["PYTHONPATH"] = f"{mutant_src}{os.pathsep}{TESTS_DIR}"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["BARGE_NO_UPDATE_CHECK"] = "1"
    return env


def _run_mutant(mutant: Mutant) -> MutantOutcome:
    assert _WORKER_SRC_DIR is not None
    target = _WORKER_SRC_DIR / mutant.rel_path
    original = _WORKER_ORIGINALS[mutant.rel_path]
    mutated = apply_mutant(original, mutant.rel_path, mutant.site_index)
    t0 = time.monotonic()
    try:
        target.write_text(mutated, encoding="utf-8")
        cmd = [
            sys.executable,
            "-m",
            "pytest",
            *_WORKER_TEST_ARGS,
            "-x",
            "-q",
            "--timeout=15",
            "-p",
            "no:cacheprovider",
        ]
        try:
            proc = subprocess.run(
                cmd,
                cwd=REPO_ROOT,
                env=_offline_env(_WORKER_SRC_DIR),
                capture_output=True,
                text=True,
                timeout=_WORKER_TIMEOUT_S,
            )
            killed = proc.returncode != 0
            detail = "killed" if killed else "survived"
        except subprocess.TimeoutExpired:
            killed = True
            detail = "killed (timeout)"
    finally:
        target.write_text(original, encoding="utf-8")
    return MutantOutcome(
        mutant=mutant,
        killed=killed,
        elapsed_s=time.monotonic() - t0,
        detail=detail,
    )


def _selected_test_files() -> tuple[str, ...]:
    files = tuple(path for path in PYTEST_FILES if (REPO_ROOT / path).is_file())
    if not files:
        raise RuntimeError("no target test files found")
    return files


def run_gate(
    limit: int = 80,
    min_kill_rate: float = 0.90,
    workers: int = 4,
    timeout_s: int = 120,
) -> dict[str, object]:
    start = time.monotonic()
    all_mutants = discover_mutants(SRC_DIR, TARGET_MODULES)
    selected = sample_mutants(all_mutants, limit)
    if not selected:
        raise RuntimeError("no mutants generated")

    originals = {
        rel: (SRC_DIR / rel).read_text(encoding="utf-8") for rel in {m.rel_path for m in selected}
    }
    test_args = _selected_test_files()

    outcomes: list[MutantOutcome] = []
    with (
        tempfile.TemporaryDirectory(prefix="barge-mutate-", dir="/tmp") as tmp,
        ProcessPoolExecutor(
            max_workers=workers,
            initializer=_init_worker,
            initargs=(tmp, originals, test_args, timeout_s),
        ) as pool,
    ):
        futures = [pool.submit(_run_mutant, mutant) for mutant in selected]
        for fut in as_completed(futures):
            outcomes.append(fut.result())

    outcomes.sort(key=lambda o: (o.mutant.rel_path, o.mutant.lineno, o.mutant.site_index))
    total = len(outcomes)
    killed = sum(1 for o in outcomes if o.killed)
    survived_items = [o.mutant.label for o in outcomes if not o.killed]
    survived = len(survived_items)
    kill_rate = round(killed / total, 4) if total else 0.0
    elapsed_s = round(time.monotonic() - start, 2)
    return {
        "total": total,
        "killed": killed,
        "survived": survived,
        "kill_rate": kill_rate,
        "min_kill_rate": min_kill_rate,
        "passed": kill_rate >= min_kill_rate,
        "elapsed_s": elapsed_s,
        "discovered_total": len(all_mutants),
        "survivors": survived_items,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="mutate",
        description="Run parallel AST mutation testing against barge.kernel and barge.store.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=80,
        help="Maximum stratified mutants to evaluate (0 for all; default 80).",
    )
    parser.add_argument(
        "--min-kill-rate",
        type=float,
        default=0.90,
        help="Minimum required kill rate in [0.0, 1.0] (default 0.90).",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=4,
        help="Parallel worker processes (default 4).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON summary to stdout.",
    )
    args = parser.parse_args(argv)

    result = run_gate(
        limit=args.limit,
        min_kill_rate=args.min_kill_rate,
        workers=max(1, args.workers),
    )

    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(
            f"mutants: {result['killed']}/{result['total']} killed "
            f"({float(result['kill_rate']) * 100:.1f}%, "
            f"min {float(result['min_kill_rate']) * 100:.1f}%) "
            f"in {result['elapsed_s']}s"
        )
        survivors = result["survivors"]
        if isinstance(survivors, list) and survivors:
            print("surviving mutants:")
            for item in survivors:
                print(f"  {item}")

    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
