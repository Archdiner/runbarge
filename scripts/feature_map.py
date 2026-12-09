from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
MAP_PATH = REPO / "FEATURE_MAP.json"
SCAN_ROOTS = (SRC / "barge",)
SCAN_FILES = (REPO / "SKILL.md",)
BARGE_CMD = re.compile(r"`barge\s+([a-z0-9_-]+)(?:\s|`)")


def _import_registry() -> Any:
    if str(SRC) not in sys.path:
        sys.path.insert(0, str(SRC))
    import barge
    from barge.kernel.outcome import EXIT_CODES
    from barge.surfaces.registry import COMMAND_REGISTRY, GLOBAL_FLAGS, mcp_tools

    return barge, EXIT_CODES, COMMAND_REGISTRY, GLOBAL_FLAGS, mcp_tools


def _arg_row(arg: Any) -> dict[str, Any]:
    return {
        "name": arg.name,
        "kind": arg.kind,
        "flag": arg.flag,
        "required": arg.required,
        "default": arg.default,
        "many": arg.many,
        "rest": arg.rest,
        "experimental": arg.experimental,
    }


def build() -> dict[str, Any]:
    barge, exit_codes, registry, _, mcp_tools = _import_registry()
    commands = [
        {
            "verb": command.verb,
            "mode": command.mode,
            "rents": command.rents,
            "experimental": command.experimental,
            "mcp_tool": command.mcp,
            "args": [_arg_row(arg) for arg in command.args],
            "outcomes": [kind.value for kind in command.outcomes],
            "data_keys": list(command.data_keys),
        }
        for command in sorted(registry.values(), key=lambda item: item.verb)
    ]
    tools = sorted(mcp_tools(), key=lambda item: str(item["name"]))
    return {
        "version": barge.__version__,
        "exit_codes": {
            kind.value: code for kind, code in sorted(exit_codes.items(), key=lambda kv: kv[1])
        },
        "commands": commands,
        "mcp_tools": tools,
    }


def render(payload: dict[str, Any]) -> str:
    return json.dumps(payload, indent=2, sort_keys=True) + "\n"


def _scan_text(text: str, where: Path) -> list[str]:
    _, _, registry, global_flags, _ = _import_registry()
    valid = set(registry) | set(global_flags)
    problems = []
    for match in BARGE_CMD.finditer(text):
        verb = match.group(1)
        if verb not in valid:
            problems.append(f"{where}: unknown command `barge {verb}`")
    return problems


def scan_references() -> list[str]:
    problems: list[str] = []
    for root in SCAN_ROOTS:
        for path in sorted(root.rglob("*.py")):
            problems.extend(_scan_text(path.read_text(), path))
    for path in SCAN_FILES:
        if path.exists():
            problems.extend(_scan_text(path.read_text(), path))
    return problems


def check() -> int:
    payload = build()
    expected = render(payload)
    if not MAP_PATH.exists():
        print(f"{MAP_PATH} is missing; run `python scripts/feature_map.py --write`")
        return 1
    if MAP_PATH.read_text() != expected:
        print(f"{MAP_PATH} is stale; run `python scripts/feature_map.py --write`")
        return 1
    problems = scan_references()
    for problem in problems:
        print(problem)
    return 1 if problems else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate or check FEATURE_MAP.json")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--write", action="store_true", help="write FEATURE_MAP.json")
    group.add_argument("--check", action="store_true", help="fail if the map or commands drift")
    args = parser.parse_args(argv)
    if args.check:
        return check()
    text = render(build())
    if args.write:
        MAP_PATH.write_text(text)
        return 0
    sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
