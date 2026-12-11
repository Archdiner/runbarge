from __future__ import annotations

import secrets
import shlex
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..kernel.ids import BoxName, box_name, install_id, job_name
from ..kernel.outcome import BudgetExceeded, InvalidInput, Outcome, ok
from ..kernel.presets import apply_preset
from ..kernel.sdl import render
from ..kernel.settings import EXPERIMENTAL_ENV, experimental_enabled
from ..kernel.spec import DEFAULT_IMAGE, BoxSpec, parse_list, parse_models
from ..store.config import config_path
from ..workflows.env import WriteEnv
from ..workflows.read import boxes, doctor, remote
from ..workflows.views import box_view
from ..workflows.write import (
    account,
    down,
    durable,
    fleet,
    init_cmd,
    jobs,
    transfer,
    up,
    watcher,
)

Values = Mapping[str, Any]


def _noop_write(_: str) -> None:
    return None


@dataclass(frozen=True)
class Context:
    env: WriteEnv
    key_source: str
    env_vars: Mapping[str, str]
    prompt_key: Callable[[], str]
    write_out: Callable[[str], None] = _noop_write
    as_json: bool = False


def spec_from(values: Values) -> BoxSpec:
    budget = values.get("budget")
    persist = str(values.get("persist") or "") or None
    spec = BoxSpec(
        gpu_models=parse_models(str(values.get("gpu") or "")) or parse_models(None),
        gpus=int(values.get("gpus", 1)),
        cpu=float(values.get("cpu", 8.0)),
        mem=str(values.get("mem") or "48Gi"),
        disk=str(values.get("disk") or "60Gi"),
        persist=persist,
        image=str(values.get("image") or DEFAULT_IMAGE),
        setup=str(values.get("setup") or ""),
        hours=float(values.get("hours", 3.0)),
        max_usd_hr=float(values["max_usd_hr"]) if values.get("max_usd_hr") is not None else 1.0,
        max_uact=int(values.get("max_uact") or 0) or None,
        deny_providers=parse_list(str(values.get("deny") or "")),
        budget_usd=float(budget) if budget is not None else None,
        retries=int(values.get("retries", 2)),
    )
    preset = str(values.get("preset") or "").strip()
    return apply_preset(spec, preset) if preset else spec


def _name(values: Values) -> BoxName:
    return box_name(str(values.get("name") or ""))


def _budget_for(ctx: Context, spec: BoxSpec) -> Any:
    return ctx.env.budget(spec.hours * 3600 + 600)


def _check_spend(ctx: Context, spec: BoxSpec, require_pilot: bool) -> None:
    problem = up.daily_budget_problem(ctx.env, spec, require_pilot)
    if problem:
        raise BudgetExceeded(problem)


def _with_timeout(ctx: Context, values: Values) -> Context:
    minutes = float(values.get("start_timeout") or 0)
    if minutes <= 0:
        return ctx
    ctx.env.settings = ctx.env.settings.with_start_timeout(minutes)
    return ctx


def job_command(argv: list[str]) -> str:
    rest = argv[1:] if argv and argv[0] == "--" else argv
    if not rest:
        raise InvalidInput("run needs a command after --")
    return rest[0] if len(rest) == 1 else shlex.join(rest)


def h_inventory(ctx: Context, v: Values) -> Outcome:
    raw_gpu = str(v.get("gpu") or "").strip()
    models = parse_models(raw_gpu) if raw_gpu else ()
    raw_cap = float(v.get("max_usd_hr") or 0.0)
    cap = raw_cap if raw_cap > 0 else None
    return boxes.inventory(ctx.env, models, cap, ctx.env.budget(60))


def h_quote(ctx: Context, v: Values) -> Outcome:
    spec = spec_from(v)
    return fleet.quote(_with_timeout(ctx, v).env, spec, ctx.env.budget(900))


def h_up(ctx: Context, v: Values) -> Outcome:
    spec = spec_from(v)
    name = _name(v)
    if v.get("dry_run"):
        sdl = render(
            spec,
            token="TOKEN",
            run=None,
            uact_ceiling=ctx.env.rates().uact_ceiling(spec.max_usd_hr),
            agent_source=ctx.env.agent_source,
        )
        return ok({"sdl": sdl})
    _check_spend(ctx, spec, bool(v.get("require_pilot")))
    env = _with_timeout(ctx, v).env
    record = up.start_box(env, name, spec, _budget_for(ctx, spec))
    return ok(box_view(record, env.rates(), env.clock.now()), f"{name} is ready")


def h_run(ctx: Context, v: Values) -> Outcome:
    ckpt_dir_raw = str(v.get("ckpt_dir") or "").strip()
    webhook = str(v.get("webhook") or "").strip()
    wants_durable = bool(v.get("durable")) or bool(ckpt_dir_raw)
    wants_experimental = wants_durable or bool(webhook) or int(v.get("max_epochs", 3)) != 3
    if wants_experimental and not experimental_enabled(ctx.env_vars):
        raise InvalidInput(
            "durable failover, checkpoint sync, and webhooks are experimental; "
            f"pass --experimental or set {EXPERIMENTAL_ENV}=1"
        )
    spec = spec_from(v)
    cmd = job_command(list(v.get("command") or []))
    _check_spend(ctx, spec, bool(v.get("require_pilot")))
    name = box_name(str(v.get("name") or "") or "run-" + secrets.token_hex(4))
    env = _with_timeout(ctx, v).env
    if wants_durable:
        ckpt_dir = (
            Path(ckpt_dir_raw).expanduser() if ckpt_dir_raw else env.root / "checkpoints" / name
        )
        notifier = (
            watcher.WebhookNotifier(env.transport, webhook, experimental=True) if webhook else None
        )

        def _on_event(event: str, payload: dict[str, Any]) -> None:
            if notifier is not None:
                notifier.notify(event, payload)

        outcome = durable.run_durable(
            env,
            name,
            spec,
            cmd,
            puts=list(v.get("put") or []),
            gets=list(v.get("get") or []),
            ckpt_local_dir=ckpt_dir,
            max_epochs=int(v.get("max_epochs", 3)),
            sync_every_s=float(v.get("every", 60.0)),
            unreachable_min=float(v.get("unreachable_min", 20.0)),
            budget=_budget_for(ctx, spec),
            on_event=_on_event if notifier is not None else None,
            experimental=True,
        )
        if not outcome.ok:
            return outcome
        return ok({**outcome.data, "job_phase": "succeeded", "job_exit": 0}, outcome.message)
    return fleet.run(
        env,
        name,
        spec,
        list(v.get("put") or []),
        cmd,
        list(v.get("get") or []),
        bool(v.get("resume")),
        float(v.get("every", 60.0)),
        float(v.get("unreachable_min", 20.0)),
        _budget_for(ctx, spec),
        keep_on_fail=bool(v.get("keep_on_fail")),
    )


def h_put(ctx: Context, v: Values) -> Outcome:
    return transfer.put(
        ctx.env, _name(v), str(v["local"]), v.get("remote"), ctx.env.budget(6 * 3600)
    )


def h_get(ctx: Context, v: Values) -> Outcome:
    return transfer.get(
        ctx.env, _name(v), str(v["remote"]), v.get("local"), ctx.env.budget(6 * 3600)
    )


def h_files(ctx: Context, v: Values) -> Outcome:
    return remote.files(ctx.env, _name(v), str(v.get("path") or ""), ctx.env.budget(120))


def h_exec(ctx: Context, v: Values) -> Outcome:
    return jobs.exec_job(
        ctx.env,
        _name(v),
        job_name(str(v["job"])),
        str(v["command"]),
        bool(v.get("resume")),
        ctx.env.budget(300),
    )


def h_sh(ctx: Context, v: Values) -> Outcome:
    timeout = float(v.get("timeout", 50.0))
    return transfer.sh(ctx.env, _name(v), str(v["command"]), timeout, ctx.env.budget(timeout + 120))


def h_logs(ctx: Context, v: Values) -> Outcome:
    tail = int(v.get("tail", 4000))
    if bool(v.get("follow")):
        if ctx.as_json:
            raise InvalidInput(
                "--follow cannot be combined with --json; omit --follow to fetch one JSON document"
            )
        every = float(v.get("every", 2.0))
        return remote.logs_follow(
            ctx.env,
            _name(v),
            job_name(str(v["job"])),
            tail,
            every,
            ctx.write_out,
            ctx.env.budget(30 * 86400),
        )
    return remote.logs(ctx.env, _name(v), job_name(str(v["job"])), tail, ctx.env.budget(120))


def h_job(ctx: Context, v: Values) -> Outcome:
    return remote.job(
        ctx.env, _name(v), job_name(str(v["job"])), int(v.get("tail", 4000)), ctx.env.budget(120)
    )


def h_jobs(ctx: Context, v: Values) -> Outcome:
    raw = v.get("name")
    return remote.jobs(ctx.env, box_name(str(raw)) if raw else None, ctx.env.budget(300))


def h_kill(ctx: Context, v: Values) -> Outcome:
    return jobs.kill(ctx.env, _name(v), job_name(str(v["job"])), ctx.env.budget(120))


def h_wait(ctx: Context, v: Values) -> Outcome:
    return jobs.wait(
        ctx.env,
        _name(v),
        job_name(str(v["job"])),
        list(v.get("get") or []),
        bool(v.get("down")),
        float(v.get("every", 60.0)),
        float(v.get("unreachable_min", 20.0)),
        ctx.env.budget(30 * 86400),
        keep_on_fail=bool(v.get("keep_on_fail")),
    )


def h_cost(ctx: Context, v: Values) -> Outcome:
    raw = v.get("name")
    return boxes.cost(ctx.env, box_name(str(raw)) if raw else None, ctx.env.budget(120))


def h_status(ctx: Context, v: Values) -> Outcome:
    return boxes.status(ctx.env, _name(v), ctx.env.budget(120))


def h_receipt(ctx: Context, v: Values) -> Outcome:
    return boxes.receipt_of(ctx.env, _name(v), ctx.env.budget(60))


def h_down(ctx: Context, v: Values) -> Outcome:
    return down.down(ctx.env, _name(v), ctx.env.budget(900))


def h_ls(ctx: Context, v: Values) -> Outcome:
    return boxes.ls(ctx.env, ctx.env.budget(300))


def h_gc(ctx: Context, v: Values) -> Outcome:
    return fleet.gc(ctx.env, bool(v.get("yes")), ctx.env.budget(1800))


def h_ledger(ctx: Context, v: Values) -> Outcome:
    return boxes.ledger(ctx.env, bool(v.get("providers")))


def h_canary(ctx: Context, v: Values) -> Outcome:
    return boxes.canary(ctx.env, ctx.env.budget(300))


def h_login(ctx: Context, v: Values) -> Outcome:
    env_key = ctx.env_vars.get("AKASH_API_KEY", "")
    key = env_key or ctx.prompt_key().strip()
    return account.login(ctx.env, key, bool(env_key), ctx.env.budget(120))


def h_doctor(ctx: Context, v: Values) -> Outcome:
    if v.get("repair"):
        raw = str(v.get("install_id") or "")
        return account.repair(ctx.env.root, install_id(raw) if raw else None)
    return doctor.doctor(ctx.env, ctx.key_source, ctx.env.budget(120))


def h_skill(ctx: Context, v: Values) -> Outcome:
    if v.get("action") != "install":
        raise InvalidInput("the only skill action is install: `barge skill install`")
    return account.skill_install(Path(str(v.get("path") or ".")), bool(v.get("force")))


def h_demo(ctx: Context, v: Values) -> Outcome:
    return account.demo(ctx.env, ctx.env.budget(3600))


def h_update(ctx: Context, v: Values) -> Outcome:
    return account.update(ctx.env, bool(v.get("check")), ctx.env_vars)


def h_uninstall(ctx: Context, v: Values) -> Outcome:
    if not v.get("yes"):
        extra = " and local state" if v.get("purge") else ""
        raise InvalidInput(f"this removes the keychain entry{extra}; rerun with --yes")
    return account.uninstall(ctx.env.root, bool(v.get("purge")))


def h_watch(ctx: Context, v: Values) -> Outcome:
    if not experimental_enabled(ctx.env_vars):
        raise InvalidInput(
            f"watch is experimental; pass --experimental or set {EXPERIMENTAL_ENV}=1"
        )
    return watcher.watch_detached(
        ctx.env,
        _name(v),
        job_name(str(v["job"])),
        ctx.env.budget(30 * 86400),
        every=float(v.get("every", 30.0)),
        unreachable_min=float(v.get("unreachable_min", 20.0)),
        webhook_url=str(v.get("webhook") or ""),
        webhook_secret=str(v.get("webhook_secret") or ""),
        close_on_done=bool(v.get("down")),
        experimental=True,
    )


def h_init(ctx: Context, v: Values) -> Outcome:
    raw_path = str(v.get("config_path") or "").strip()
    target = Path(raw_path).expanduser() if raw_path else config_path(ctx.env_vars)
    budget = v.get("budget_per_day")
    return init_cmd.init_config(
        target,
        budget_usd_per_day=float(budget) if budget is not None else 10.0,
        require_pilot=bool(v.get("require_pilot")),
        deny=parse_list(str(v.get("deny") or "")),
        force=bool(v.get("force")),
    )


HANDLERS: Mapping[str, Callable[[Context, Values], Outcome]] = {
    "inventory": h_inventory,
    "quote": h_quote,
    "up": h_up,
    "run": h_run,
    "put": h_put,
    "get": h_get,
    "files": h_files,
    "exec": h_exec,
    "sh": h_sh,
    "logs": h_logs,
    "job": h_job,
    "jobs": h_jobs,
    "kill": h_kill,
    "wait": h_wait,
    "cost": h_cost,
    "status": h_status,
    "receipt": h_receipt,
    "down": h_down,
    "ls": h_ls,
    "gc": h_gc,
    "ledger": h_ledger,
    "canary": h_canary,
    "login": h_login,
    "doctor": h_doctor,
    "skill": h_skill,
    "demo": h_demo,
    "update": h_update,
    "uninstall": h_uninstall,
    "watch": h_watch,
    "init": h_init,
}
