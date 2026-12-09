from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
ROOT = SRC / "barge"

NETWORK = {"request", "get", "post", "put", "delete", "head", "patch"}
KERNEL_BANNED = frozenset(
    {
        "fcntl",
        "getpass",
        "http",
        "keyring",
        "os",
        "requests",
        "shutil",
        "signal",
        "socket",
        "sqlite3",
        "subprocess",
        "sys",
        "tempfile",
        "time",
        "urllib",
    }
)
KERNEL_IO_ATTRS = frozenset(
    {
        "exists",
        "glob",
        "is_dir",
        "is_file",
        "iterdir",
        "mkdir",
        "open",
        "read_bytes",
        "read_text",
        "rglob",
        "stat",
        "unlink",
        "write_bytes",
        "write_text",
    }
)
STDIO_ATTRS = frozenset({"stdout", "stderr", "stdin", "exit"})
SUPPRESSION = re.compile(r"#\s*(?:noqa|type:\s*ignore|TODO|HACK)\b", re.IGNORECASE)
BARGE_CMD = re.compile(r"`barge\s+([a-z0-9_-]+)(?:\s|`)")
WRITE_SYMBOLS = frozenset({"WriteStore", "WriteTx", "WriteEnv", "write_tx"})
AGENT_BANNED_CREDENTIALS = (
    "AWS_SECRET_ACCESS_KEY",
    "AWS_ACCESS_KEY_ID",
    "R2_SECRET",
    "S3_SECRET",
    "boto3",
)


def module_name(path: Path) -> str:
    rel = path.relative_to(SRC).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def resolve_imports(path: Path, tree: ast.AST) -> list[tuple[int, str, list[str]]]:
    mod = module_name(path)
    pkg_parts = mod.split(".") if path.name == "__init__.py" else mod.split(".")[:-1]
    out: list[tuple[int, str, list[str]]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                out.append((node.lineno, alias.name, []))
        elif isinstance(node, ast.ImportFrom):
            names = [a.name for a in node.names]
            if node.level:
                base = pkg_parts[: len(pkg_parts) - node.level + 1]
                target = ".".join([*base, node.module]) if node.module else ".".join(base)
            else:
                target = node.module or ""
            out.append((node.lineno, target, names))
    return out


def _starts_with_any(name: str, prefixes: tuple[str, ...]) -> bool:
    return any(name == p or name.startswith(p + ".") for p in prefixes)


def _check_layers(path: Path, mod: str, imports: list[tuple[int, str, list[str]]]) -> list[str]:
    problems: list[str] = []
    rel = path.relative_to(REPO)
    for line, target, names in imports:
        top = target.split(".")[0]
        if mod.startswith("barge.kernel"):
            if top in KERNEL_BANNED:
                problems.append(f"{rel}:{line}: kernel imports I/O module {target!r}")
            if target.startswith("barge.") and not _starts_with_any(target, ("barge.kernel",)):
                problems.append(f"{rel}:{line}: kernel imports {target!r}")
        elif mod.startswith("barge.store"):
            if top == "requests":
                problems.append(f"{rel}:{line}: store imports requests")
            if target.startswith("barge.") and not _starts_with_any(
                target, ("barge.kernel", "barge.store")
            ):
                problems.append(f"{rel}:{line}: store imports {target!r}")
        elif mod.startswith("barge.akash"):
            if target.startswith("barge.") and not _starts_with_any(
                target, ("barge.kernel", "barge.akash")
            ):
                problems.append(f"{rel}:{line}: akash imports {target!r}")
        elif mod == "barge.remote.agent":
            if top in {"barge", "requests", "keyring"}:
                problems.append(f"{rel}:{line}: box agent must stay stdlib-only ({target!r})")
        elif mod.startswith("barge.remote"):
            allowed = ("barge.kernel", "barge.akash.ops", "barge.akash.transport", "barge.remote")
            if target.startswith("barge.") and not _starts_with_any(target, allowed):
                problems.append(f"{rel}:{line}: remote imports {target!r}")
        elif mod.startswith("barge.workflows.read"):
            allowed = (
                "barge.kernel",
                "barge.store",
                "barge.akash",
                "barge.remote",
                "barge.workflows",
            )
            if target.startswith("barge.") and (
                not _starts_with_any(target, allowed)
                or _starts_with_any(target, ("barge.workflows.write",))
            ):
                problems.append(f"{rel}:{line}: read workflow imports {target!r}")
            for name in names:
                if name in WRITE_SYMBOLS:
                    problems.append(f"{rel}:{line}: read workflow imports write symbol {name!r}")
        elif mod.startswith("barge.workflows"):
            allowed = (
                "barge.kernel",
                "barge.store",
                "barge.akash",
                "barge.remote",
                "barge.workflows",
            )
            if target.startswith("barge.") and not _starts_with_any(target, allowed):
                problems.append(f"{rel}:{line}: workflow imports {target!r}")
    return problems


def _valid_verbs() -> frozenset[str]:
    if str(SRC) not in sys.path:
        sys.path.insert(0, str(SRC))
    from barge.surfaces.registry import GLOBAL_FLAGS, verbs

    return verbs() | frozenset(GLOBAL_FLAGS)


def check_agent_credentials(text: str, rel: Path | str = "src/barge/remote/agent.py") -> list[str]:
    problems: list[str] = []
    for idx, line in enumerate(text.splitlines(), 1):
        for token in AGENT_BANNED_CREDENTIALS:
            if token in line:
                problems.append(
                    f"{rel}:{idx}: forbidden off-box credential or SDK reference "
                    f"{token!r} in box agent"
                )
    return problems


def check(path: Path, valid_verbs: frozenset[str]) -> list[str]:
    text = path.read_text()
    tree = ast.parse(text, filename=str(path))
    rel = path.relative_to(REPO)
    mod = module_name(path)
    imports = resolve_imports(path, tree)
    problems = _check_layers(path, mod, imports)

    for idx, line in enumerate(text.splitlines(), 1):
        if SUPPRESSION.search(line):
            problems.append(f"{rel}:{idx}: forbidden suppression comment")

    io_allowed = mod in {"barge.surfaces.cli.io", "barge.remote.agent"}
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "requests"
            and node.func.attr in NETWORK
            and not any(k.arg == "timeout" for k in node.keywords)
        ):
            problems.append(f"{rel}:{node.lineno}: requests.{node.func.attr} without timeout")
        if isinstance(node, ast.ExceptHandler) and node.type is None:
            problems.append(f"{rel}:{node.lineno}: bare except")
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if "uakt" in node.value:
                problems.append(f"{rel}:{node.lineno}: uakt literal")
            if "\u2014" in node.value:
                problems.append(f"{rel}:{node.lineno}: em dash in string literal")
            for match in BARGE_CMD.finditer(node.value):
                verb = match.group(1)
                if verb not in valid_verbs:
                    problems.append(f"{rel}:{node.lineno}: unknown command `barge {verb}`")
        if isinstance(node, ast.Constant) and isinstance(node.value, float) and node.value == 7.5:
            problems.append(f"{rel}:{node.lineno}: hardcoded 7.5s block time literal")
        if not io_allowed:
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "print"
            ):
                problems.append(f"{rel}:{node.lineno}: print() outside cli/io.py")
            if (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and node.value.id == "sys"
                and node.attr in STDIO_ATTRS
            ):
                problems.append(f"{rel}:{node.lineno}: sys.{node.attr} outside cli/io.py")
            if (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and node.value.id == "signal"
                and node.attr == "signal"
            ):
                problems.append(f"{rel}:{node.lineno}: signal.signal outside cli/io.py")
        if mod.startswith("barge.kernel"):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "open"
            ):
                problems.append(f"{rel}:{node.lineno}: open() inside kernel")
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in KERNEL_IO_ATTRS
            ):
                problems.append(
                    f"{rel}:{node.lineno}: filesystem I/O .{node.func.attr}() in kernel"
                )
        if mod.startswith("barge.workflows.read") and (
            isinstance(node, ast.Attribute) and node.attr == "write_tx"
        ):
            problems.append(f"{rel}:{node.lineno}: read workflow calls write_tx")

    if mod == "barge.remote.agent":
        problems.extend(check_agent_credentials(text, rel))

    if mod != "barge.akash.transport" and any(t == "requests" for _, t, _ in imports):
        problems.append(f"{rel}: requests imported outside akash/transport.py")
    return problems


def lint_all() -> list[str]:
    valid_verbs = _valid_verbs()
    problems: list[str] = []
    for path in sorted(ROOT.rglob("*.py")):
        problems.extend(check(path, valid_verbs))
    return problems


def main() -> int:
    problems = lint_all()
    for problem in problems:
        print(problem)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
