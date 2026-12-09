from __future__ import annotations

import argparse
import os
from collections.abc import Mapping
from typing import Any

from ... import __version__
from ...kernel.outcome import EXIT_CODES, Failure, InvalidInput, Kind, Outcome
from ..registry import COMMAND_REGISTRY, NOTICE_EXEMPT, Arg, Command
from . import io

REPAIR_VERBS = frozenset({"doctor", "uninstall"})


class ArgumentError(Exception):
    pass


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Any:
        raise ArgumentError(f"{self.prog}: {message}")


def _add(p: argparse.ArgumentParser, arg: Arg) -> None:
    kinds: dict[str, type] = {"str": str, "int": int, "float": float}
    if arg.rest:
        p.add_argument(arg.name, nargs=argparse.REMAINDER, help=arg.help)
        return
    if arg.flag is None:
        p.add_argument(
            arg.name,
            nargs=None if arg.required else "?",
            default=arg.default,
            type=kinds.get(arg.kind, str),
            help=arg.help,
        )
        return
    dest = arg.name
    if arg.kind == "bool":
        p.add_argument(arg.flag, dest=dest, action="store_true", help=arg.help)
    elif arg.many:
        p.add_argument(arg.flag, dest=dest, action="append", default=[], help=arg.help)
    else:
        p.add_argument(
            arg.flag,
            dest=dest,
            type=kinds[arg.kind],
            default=arg.default,
            required=arg.required,
            help=arg.help,
        )


def build_parser() -> argparse.ArgumentParser:
    p = Parser(prog="barge", description="Rent Akash GPUs from an agent session.")
    p.add_argument("--version", action="version", version=f"barge {__version__}")
    p.add_argument("--json", action="store_true", help="one JSON document on stdout")
    sub = p.add_subparsers(dest="verb", required=True, parser_class=Parser)
    for command in COMMAND_REGISTRY.values():
        sp = sub.add_parser(command.verb, help=command.help, description=command.help)
        for arg in command.args:
            _add(sp, arg)
    return p


def parse(argv: list[str]) -> tuple[str, dict[str, Any], bool]:
    wants_json = "--json" in argv and ("--" not in argv or argv.index("--json") < argv.index("--"))
    if wants_json:
        cut = argv.index("--") if "--" in argv else len(argv)
        argv = [a for a in argv[:cut] if a != "--json"] + argv[cut:]
    ns = build_parser().parse_args(argv)
    values = {k: v for k, v in vars(ns).items() if k not in ("verb", "json")}
    return str(ns.verb), values, bool(ns.json or wants_json)


def deliver(verb: str, outcome: Outcome, as_json: bool) -> int:
    if as_json:
        io.emit_json(outcome.to_json())
    else:
        from .render import human

        stdout, stderr = human(verb, outcome)
        for line in stdout:
            io.out(line)
        for line in stderr:
            io.err(line)
    return outcome.exit_code


def invalid(message: str) -> Outcome:
    return Outcome(Kind.INVALID_INPUT, {}, message, ("barge --help",))


def make_env(say: Any, *, env_vars: Mapping[str, str]) -> Any:
    from ..bootstrap import make_env as _make_env

    return _make_env(say, env_vars=env_vars)


def update_notice(env: Any, env_vars: Mapping[str, str]) -> Any:
    from ...workflows.write.account import update_notice as _update_notice

    return _update_notice(env, env_vars)


def execute(verb: str, values: Mapping[str, Any], env_vars: Mapping[str, str]) -> Outcome:
    from ..handlers import HANDLERS, Context

    command: Command = COMMAND_REGISTRY[verb]
    try:
        env, source = make_env(io.err, env_vars=env_vars)
    except Failure as exc:
        if verb in REPAIR_VERBS and (values.get("repair") or values.get("purge")):
            from ...kernel.settings import Settings
            from ...store import config as store_config
            from ...workflows.write import account

            if verb == "uninstall" and values.get("purge") and not values.get("yes"):
                raise InvalidInput(
                    "pass --yes to confirm removing the API key and state directory"
                ) from None
            settings: Settings = store_config.load_settings(env=env_vars)
            if verb == "uninstall":
                return account.uninstall(settings.state_dir, bool(values.get("purge")))
            raw = str(values.get("install_id") or "")
            from ...kernel.ids import install_id

            return account.repair(settings.state_dir, install_id(raw) if raw else None)
        return exc.outcome()
    if verb not in NOTICE_EXEMPT:
        notice = update_notice(env, env_vars)
        if notice:
            io.err(notice)
    ctx = Context(env, source, env_vars, lambda: io.prompt_secret("Akash API key (hidden): "))
    if command.verb == "mcp":
        from ..mcp.server import serve

        serve(ctx)
        return Outcome(Kind.OK)
    return HANDLERS[verb](ctx, values)


def main(argv: list[str] | None = None) -> int:
    argv = list(argv if argv is not None else [])
    as_json = "--json" in argv
    try:
        verb, values, as_json = parse(argv)
    except ArgumentError as exc:
        return deliver("", invalid(str(exc)), as_json)
    with io.signals():
        try:
            outcome = execute(verb, values, os.environ)
        except io.Interrupted as exc:
            io.err(f"barge: stopped by signal {exc.signum}")
            return exc.exit_code
        except Exception as exc:
            from ...store.db import ReentrantWrite
            from ...workflows.env import NetworkInsideWriteTx

            if isinstance(exc, (ReentrantWrite, NetworkInsideWriteTx)):
                raise
            from ...workflows.outcomes import to_outcome

            mapped = to_outcome(exc)
            if mapped is None:
                raise
            outcome = mapped
    if verb == "mcp" and outcome.ok:
        return 0
    return deliver(verb, outcome, as_json)


def entry() -> None:
    io.run(main)


assert set(EXIT_CODES) == set(Kind)
