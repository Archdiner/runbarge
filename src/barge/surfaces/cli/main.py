from __future__ import annotations

import argparse
import os
from collections.abc import Mapping
from typing import Any

from ... import __version__
from ...kernel.outcome import EXIT_CODES, Failure, InvalidInput, Kind, Outcome
from ...kernel.settings import EXPERIMENTAL_ENV, experimental_enabled
from ..registry import COMMAND_REGISTRY, NOTICE_EXEMPT, Arg, Command
from . import io

REPAIR_VERBS = frozenset({"doctor", "uninstall"})


class ArgumentError(Exception):
    pass


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Any:
        raise ArgumentError(f"{self.prog}: {message}")


def _add(p: argparse.ArgumentParser, arg: Arg, *, include_experimental: bool = False) -> None:
    kinds: dict[str, type] = {"str": str, "int": int, "float": float}
    help_text = argparse.SUPPRESS if (arg.experimental and not include_experimental) else arg.help
    if arg.rest:
        p.add_argument(arg.name, nargs=argparse.REMAINDER, help=help_text)
        return
    if arg.flag is None:
        p.add_argument(
            arg.name,
            nargs=None if arg.required else "?",
            default=arg.default,
            type=kinds.get(arg.kind, str),
            help=help_text,
        )
        return
    dest = arg.name
    if arg.kind == "bool":
        flags = ("-f", arg.flag) if arg.flag == "--follow" else (arg.flag,)
        p.add_argument(*flags, dest=dest, action="store_true", help=help_text)
    elif arg.many:
        p.add_argument(arg.flag, dest=dest, action="append", default=[], help=help_text)
    else:
        p.add_argument(
            arg.flag,
            dest=dest,
            type=kinds[arg.kind],
            default=arg.default,
            required=arg.required,
            help=help_text,
        )


def build_parser(*, include_experimental: bool | None = None) -> argparse.ArgumentParser:
    if include_experimental is None:
        include_experimental = experimental_enabled(os.environ)
    p = Parser(prog="barge", description="Rent Akash GPUs from an agent session.")
    p.add_argument("--version", action="version", version=f"barge {__version__}")
    p.add_argument("--json", action="store_true", help="one JSON document on stdout")
    p.add_argument(
        "--experimental",
        action="store_true",
        help="enable experimental commands and flags"
        if include_experimental
        else argparse.SUPPRESS,
    )
    sub = p.add_subparsers(dest="verb", required=True, parser_class=Parser)
    for command in COMMAND_REGISTRY.values():
        if command.experimental and not include_experimental:
            continue
        sp = sub.add_parser(command.verb, help=command.help, description=command.help)
        sp.add_argument("--json", action="store_true", help="one JSON document on stdout")
        for arg in command.args:
            _add(sp, arg, include_experimental=include_experimental)
    return p


def _first_verb(argv: list[str]) -> str | None:
    cut = argv.index("--") if "--" in argv else len(argv)
    for token in argv[:cut]:
        if not token.startswith("-"):
            return token
    return None


def parse(
    argv: list[str], env_vars: Mapping[str, str] | None = None
) -> tuple[str, dict[str, Any], bool, bool]:
    env = os.environ if env_vars is None else env_vars
    cut = argv.index("--") if "--" in argv else len(argv)
    head, tail = argv[:cut], argv[cut:]
    wants_json = "--json" in head
    wants_experimental = "--experimental" in head
    cleaned = [a for a in head if a not in ("--json", "--experimental")] + tail
    allow_exp = experimental_enabled(env, flag=wants_experimental)
    first = _first_verb(cleaned)
    if (
        first is not None
        and first in COMMAND_REGISTRY
        and COMMAND_REGISTRY[first].experimental
        and not allow_exp
    ):
        raise InvalidInput(
            f"{first} is experimental; pass --experimental or set {EXPERIMENTAL_ENV}=1"
        )
    ns = build_parser(include_experimental=allow_exp).parse_args(cleaned)
    values = {k: v for k, v in vars(ns).items() if k not in ("verb", "json", "experimental")}
    return (
        str(ns.verb),
        values,
        bool(ns.json or wants_json),
        bool(ns.experimental or wants_experimental),
    )


def deliver(verb: str, outcome: Outcome, as_json: bool) -> int:
    if as_json:
        io.emit_json(outcome.to_json())
        if not outcome.ok:
            first = outcome.message.splitlines()[0] if outcome.message else outcome.kind.value
            io.err(f"barge: {outcome.kind.value}: {first}")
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


def recovery_settings(env_vars: Mapping[str, str]) -> Any:
    """Load settings for a repair verb, falling back when config.toml is unreadable."""
    from ...kernel.settings import parse_settings
    from ...store import config as store_config

    try:
        return store_config.load_settings(env=env_vars)
    except InvalidInput:
        return parse_settings({}, env_vars, store_config.default_state_dir(env_vars))


def recover_without_env(
    verb: str, values: Mapping[str, Any], env_vars: Mapping[str, str]
) -> Outcome | None:
    """Run verbs that can make progress without a loaded environment."""
    if verb == "init":
        from pathlib import Path

        from ...kernel.spec import parse_list
        from ...store import config as store_config
        from ...workflows.write import init_cmd

        raw_path = str(values.get("config_path") or values.get("path") or "").strip()
        target = Path(raw_path).expanduser() if raw_path else store_config.config_path(env_vars)
        budget = values.get("budget_per_day")
        return init_cmd.init_config(
            target,
            budget_usd_per_day=float(budget) if budget is not None else 10.0,
            require_pilot=bool(values.get("require_pilot")),
            deny=parse_list(str(values.get("deny") or "")),
            force=bool(values.get("force")),
        )
    if verb not in REPAIR_VERBS:
        return None
    if verb == "doctor" and not values.get("repair"):
        return None
    from ...workflows.write import account

    if verb == "uninstall" and not values.get("yes"):
        if values.get("purge"):
            raise InvalidInput(
                "pass --yes to confirm removing the API key and state directory"
            ) from None
        raise InvalidInput("this removes the keychain entry; rerun with --yes") from None
    settings = recovery_settings(env_vars)
    if verb == "uninstall":
        return account.uninstall(settings.state_dir, bool(values.get("purge")))
    raw = str(values.get("install_id") or "")
    from ...kernel.ids import install_id

    return account.repair(settings.state_dir, install_id(raw) if raw else None)


def execute(
    verb: str, values: Mapping[str, Any], env_vars: Mapping[str, str], *, as_json: bool = False
) -> Outcome:
    from ..handlers import HANDLERS, Context

    command: Command = COMMAND_REGISTRY[verb]
    try:
        env, source = make_env(io.err, env_vars=env_vars)
    except Failure as exc:
        recovered = recover_without_env(verb, values, env_vars)
        if recovered is not None:
            return recovered
        return exc.outcome()
    if verb not in NOTICE_EXEMPT:
        notice = update_notice(env, env_vars)
        if notice:
            io.err(notice)
    ctx = Context(
        env,
        source,
        env_vars,
        lambda: io.prompt_secret("Akash API key (hidden): "),
        write_out=io.write_raw,
        as_json=as_json,
    )
    if command.verb == "mcp":
        from ..mcp.server import serve

        serve(ctx)
        return Outcome(Kind.OK)
    return HANDLERS[verb](ctx, values)


def main(argv: list[str] | None = None) -> int:
    argv = list(argv if argv is not None else [])
    cut = argv.index("--") if "--" in argv else len(argv)
    as_json = "--json" in argv[:cut]
    try:
        verb, values, as_json, wants_experimental = parse(argv, os.environ)
    except ArgumentError as exc:
        return deliver("", invalid(str(exc)), as_json)
    except InvalidInput as exc:
        return deliver("", exc.outcome(), as_json)
    run_env: Mapping[str, str] = (
        {**os.environ, EXPERIMENTAL_ENV: "1"} if wants_experimental else os.environ
    )
    with io.signals():
        try:
            outcome = execute(verb, values, run_env, as_json=as_json)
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
