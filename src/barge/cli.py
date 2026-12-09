from __future__ import annotations

import argparse
import json
import secrets
import shlex
import signal
import sys
import time
from pathlib import Path
from typing import Any

from . import __version__, onboarding
from .backends.akash import AkashBackend
from .backends.base import DEFAULT_GPU_MODELS, BoxSpec
from .config import Config, load_config
from .core import ledger as ledger_mod
from .core.inventory import inventory
from .core.job import Box, Job
from .core.state import State
from .errors import (
    AkashError,
    BargeError,
    BootFailed,
    BoxError,
    BudgetError,
    Cancelled,
    CloseFailed,
    JobLost,
    NoBid,
    SetupFailed,
    StartFailed,
    Unreachable,
)


def _json_out(obj: Any) -> None:
    print(json.dumps(obj, indent=1, sort_keys=True))


def job_command(argv: list[str]) -> str:
    return argv[0] if len(argv) == 1 else shlex.join(argv)


FUNDING = {
    "trial": "Akash trial credit (the account is in its trial)",
    "balance": "your Akash balance",
    "unknown": "unknown (Akash did not say)",
}


def _receipt(box: Box) -> None:
    r = box.receipt
    if not r:
        return
    print("receipt")
    print(f"gpu       {r['gpu']}")
    print(f"provider  {r['provider']}")
    print(f"wall      {r['wall_s']}s")
    print(f"cost      ${r['cost_usd']:.4f} estimated at ${r['usd_hr']:.3f}/h")
    if r.get("uact_per_block"):
        print(
            f"price     {r['uact_per_block']:g} uact/block, priced at "
            f"{r['block_seconds']:g} s blocks; Akash's billed amount appears in "
            "`barge cost` after a few minutes"
        )
    print(f"paid from {FUNDING.get(r.get('funding', 'unknown'), r.get('funding'))}")
    print(f"outputs   {len(r['outputs'])}")
    for path in r["outputs"]:
        print(f"          {path}")
    account = "unknown" if r["account_active"] is None else r["account_active"]
    print(f"account   {account} active, {r['ours_open']} ours")


def _add_box_args(p: argparse.ArgumentParser, require_cap: bool = False) -> None:
    p.add_argument(
        "--gpu",
        default=",".join(DEFAULT_GPU_MODELS),
        help="comma list, or 'any' for every nvidia card listed now",
    )
    p.add_argument("--gpus", type=int, default=1, help="0 for a CPU-only box")
    p.add_argument("--cpu", type=float, default=8.0)
    p.add_argument("--mem", default="48Gi")
    p.add_argument("--disk", default="60Gi")
    p.add_argument("--persist", default="", help="persistent /w size, e.g. 50Gi")
    p.add_argument("--image", default=None)
    p.add_argument("--setup", default="")
    p.add_argument("--hours", type=float, default=3.0, help="hard runtime limit")
    p.add_argument(
        "--max-usd-hr",
        type=float,
        default=None if require_cap else 1.0,
        required=require_cap,
    )
    p.add_argument("--max-uact", type=int, default=0)
    p.add_argument("--deny", default="")
    p.add_argument("--retries", type=int, default=2)
    p.add_argument("--start-timeout", type=float, default=0)
    p.add_argument("--budget", type=float, default=None)
    p.add_argument("--require-pilot", action="store_true")


def _spec(args: argparse.Namespace) -> BoxSpec:
    models = (
        ["any"]
        if args.gpu.strip().lower() == "any"
        else [x.strip() for x in args.gpu.split(",") if x.strip()]
    )
    return BoxSpec(
        gpu_models=models,
        gpus=args.gpus,
        cpu=args.cpu,
        mem=args.mem,
        disk=args.disk,
        persist=args.persist or None,
        image=args.image or BoxSpec.image,
        setup=args.setup,
        hours=args.hours,
        max_usd_hr=args.max_usd_hr,
        max_uact=args.max_uact or None,
        deny_providers=[x.strip() for x in args.deny.split(",") if x.strip()],
        budget_usd=args.budget,
        retries=args.retries,
    )


def _check_budget(cfg: Config, spec: BoxSpec, require_pilot: bool) -> None:
    worst = spec.worst_case_usd
    if cfg.budget_usd_per_day is not None:
        spent = ledger_mod.today_usd(cfg.ledger_path)
        live = 0.0
        for data in State(cfg).all():
            if data.get("closed"):
                continue
            left = max(
                0.0,
                float(data.get("created", 0)) + float(data.get("hours", 0)) * 3600 - time.time(),
            )
            live += float(data.get("usd_hr", 0)) * left / 3600
        if spent + live + worst > cfg.budget_usd_per_day:
            raise BudgetError(
                f"worst case ${worst:.2f} + ${spent + live:.2f} committed today "
                f"> daily budget ${cfg.budget_usd_per_day:.2f}"
            )
    if (require_pilot or cfg.require_pilot) and worst > 1.0:
        ok = [
            r
            for r in ledger_mod.read(cfg.ledger_path)
            if not r.get("start_failed")
            and float(r.get("est_cost_usd") or 0) <= 1.0
            and (not spec.gpus or str(r.get("gpu") or "") == spec.gpu_models[0])
        ]
        if not ok:
            raise BudgetError(
                "require_pilot is on and there is no finished <=$1 pilot for this GPU"
            )


def _box_kwargs(spec: BoxSpec) -> dict[str, Any]:
    return {
        "gpu": spec.gpu_models,
        "gpus": spec.gpus,
        "cpu": spec.cpu,
        "mem": spec.mem,
        "disk": spec.disk,
        "persist": spec.persist,
        "image": spec.image,
        "setup": spec.setup,
        "hours": spec.hours,
        "max_usd_hr": spec.max_usd_hr,
        "max_uact": spec.max_uact,
        "deny": spec.deny_providers,
        "budget_usd": spec.budget_usd,
        "retries": spec.retries,
    }


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="barge", description=__doc__)
    p.add_argument("--version", action="version", version=f"barge {__version__}")
    p.add_argument("--json", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    q = sub.add_parser("quote", help="show bids for this request, then close; costs nothing")
    _add_box_args(q)

    u = sub.add_parser("up", help="deploy, take the cheapest acceptable bid, wait for /health")
    u.add_argument("name")
    _add_box_args(u, require_cap=True)
    u.add_argument("--dry-run", action="store_true", help="print the SDL and stop")

    r = sub.add_parser(
        "run", help="one-shot: rents a box, runs, fetches, closes; use exec to attach"
    )
    r.add_argument("--name", default=None)
    r.add_argument("--put", action="append", default=[], metavar="LOCAL[:REMOTE]")
    r.add_argument("--get", action="append", default=[], metavar="REMOTE[:LOCAL]")
    r.add_argument("--resume", action="store_true")
    r.add_argument("--every", type=float, default=60.0)
    r.add_argument("--unreachable-min", type=float, default=20.0)
    _add_box_args(r, require_cap=True)
    r.add_argument("command_argv", nargs=argparse.REMAINDER)

    x = sub.add_parser("put")
    x.add_argument("name")
    x.add_argument("local")
    x.add_argument("remote", nargs="?", default=None)

    x = sub.add_parser("exec", help="start a job on an existing box; never rents")
    x.add_argument("name")
    x.add_argument("job")
    x.add_argument("command")
    x.add_argument("--resume", action="store_true")

    x = sub.add_parser("get")
    x.add_argument("name")
    x.add_argument("remote")
    x.add_argument("local", nargs="?", default=None)

    x = sub.add_parser("sh", help="short command, under about 50 s")
    x.add_argument("name")
    x.add_argument("command")
    x.add_argument("--timeout", type=float, default=50.0)

    x = sub.add_parser("files", help="list files on a box")
    x.add_argument("name")
    x.add_argument("path", nargs="?", default="")

    x = sub.add_parser("logs")
    x.add_argument("name")
    x.add_argument("job")
    x.add_argument("--tail", type=int, default=4000)

    x = sub.add_parser("job")
    x.add_argument("name")
    x.add_argument("job")
    x.add_argument("--tail", type=int, default=4000)

    x = sub.add_parser("jobs")
    x.add_argument("name", nargs="?")

    x = sub.add_parser("kill")
    x.add_argument("name")
    x.add_argument("job")

    x = sub.add_parser("wait", help="block until a job ends")
    x.add_argument("name")
    x.add_argument("job")
    x.add_argument("--get", action="append", default=[], metavar="REMOTE[:LOCAL]")
    x.add_argument("--down", action="store_true")
    x.add_argument("--every", type=float, default=60.0)
    x.add_argument("--unreachable-min", type=float, default=20.0)

    x = sub.add_parser("cost", help="one box, or with no name: today, 7 days, and open boxes")
    x.add_argument("name", nargs="?")
    for name in ("status", "down"):
        x = sub.add_parser(name)
        x.add_argument("name")

    sub.add_parser("login", help="store an Akash Console API key in the OS keychain")
    sub.add_parser("doctor", help="check version, key, balance, network and open boxes")
    sk = sub.add_parser("skill", help="install agent instructions")
    sk_sub = sk.add_subparsers(dest="skill_cmd", required=True)
    si = sk_sub.add_parser("install")
    si.add_argument("--path", default=".", help="project root")
    si.add_argument("--force", action="store_true")
    sub.add_parser("demo", help="about two-minute demo")
    x = sub.add_parser("update", help="upgrade the runbarge package")
    x.add_argument(
        "--check", action="store_true", help="report current and latest, install nothing"
    )
    un = sub.add_parser("uninstall", help="remove the keychain entry and local state")
    un.add_argument("--yes", action="store_true")
    un.add_argument("--purge", action="store_true", help="also delete local state")

    sub.add_parser("ls", help="active deployments on the account")
    g = sub.add_parser("gc", help="close tracked boxes past their deadline")
    g.add_argument("--yes", action="store_true")
    led = sub.add_parser("ledger")
    led.add_argument("--providers", action="store_true")

    sub.add_parser("mcp", help="run the MCP server on stdio")
    return p


def _explain(exc: BaseException) -> str:
    if isinstance(exc, AkashError):
        if exc.status in (401, 403):
            return "the Akash key was rejected. Run `barge login` with a new Console API key"
        if exc.status == 402:
            return (
                "Akash says insufficient funds. Top up at https://console.akash.network, then retry"
            )
        if exc.status == 0:
            return "cannot reach https://console-api.akash.network on 443. Check the network"
        return f"Akash returned {exc.status}: {exc.message}"
    if isinstance(exc, CloseFailed):
        return (
            "close was not confirmed. Run `barge ls`, then `barge gc --yes`; "
            "do not assume it closed"
        )
    if isinstance(exc, BootFailed):
        return (
            f"{exc}. Barge did not retry on another provider, because the same image would "
            "fail there too"
        )
    if isinstance(exc, (SetupFailed, Cancelled)):
        return str(exc)
    if isinstance(exc, StartFailed):
        return f"{exc}. Run `barge quote` to see bids, or retry with a larger --start-timeout"
    if isinstance(exc, BudgetError):
        return f"{exc}. Raise --budget or lower --hours"
    if isinstance(exc, NoBid):
        return str(exc)
    if isinstance(exc, BoxError) and exc.status in (401, 403):
        return (
            "the box token was rejected. Run `barge ls`, then `barge down NAME` or `barge gc --yes`"
        )
    if isinstance(exc, KeyError):
        return f"{exc}. Run `barge ls` to see box names"
    return str(exc)


def strip_json(raw: list[str]) -> tuple[list[str], bool]:
    out: list[str] = []
    wants = False
    after_dashdash = False
    for item in raw:
        if item == "--" and not after_dashdash:
            after_dashdash = True
            out.append(item)
            continue
        if item == "--json" and not after_dashdash:
            wants = True
            continue
        out.append(item)
    return out, wants


def main(argv: list[str] | None = None) -> int:
    raw, wants_json = strip_json(list(sys.argv[1:] if argv is None else argv))
    args = build_parser().parse_args(raw)
    args.json = bool(getattr(args, "json", False) or wants_json)
    cfg = load_config()

    def _term(signum, frame):
        raise SystemExit(128 + signum)

    try:
        signal.signal(signal.SIGTERM, _term)
    except Exception:
        pass
    if getattr(args, "start_timeout", 0):
        cfg.start_timeout_min = args.start_timeout
        cfg.gpu_start_timeout_min = args.start_timeout
        cfg.start_timeout_set = True

    if args.cmd and args.cmd not in ("update", "doctor", "mcp"):
        notice = onboarding.maybe_notify_update(cfg)
        if notice:
            print(notice, file=sys.stderr)

    try:
        if args.cmd == "quote":
            spec = _spec(args)
            backend = AkashBackend(cfg)
            offers = backend.quote(spec)
            deny = set(spec.deny_providers)
            usable = [o for o in offers if o.provider not in deny]
            found = None if usable else backend.explain(spec, offers, deny)
            if args.json:
                _json_out([o.to_dict() for o in offers])
            else:
                for o in offers:
                    tag = "  denied" if o.provider in deny else ""
                    print(f"  bid {o.provider}  {o.gpu_model:<14} ~${o.usd_hr:.3f}/h{tag}")
            if found is not None:
                print(found.message(), file=sys.stderr)
            return 0 if usable else 4

        if args.cmd == "up":
            spec = _spec(args)
            if args.dry_run:
                print(AkashBackend(cfg, api_key="dry-run").sdl(spec, "TOKEN"))
                return 0
            state = State(cfg)
            if state.exists(args.name):
                data = state.load(args.name)
                if not data.get("closed"):
                    print(f"{args.name} already open: {data.get('url')}")
                    return 0
            _check_budget(cfg, spec, args.require_pilot)
            box = Box(name=args.name, cfg=cfg, **_box_kwargs(spec))
            box.open()
            assert box.handle is not None
            if args.json:
                _json_out(
                    {
                        "id": box.name,
                        "dseq": box.handle.dseq,
                        "provider": box.handle.provider,
                        "url": box.handle.url,
                        "gpu": box.handle.gpu,
                        "usd_hr": box.handle.usd_hr,
                        "hours": box.handle.hours,
                    }
                )
                return 0
            print(f"id       {box.name}")
            print(f"dseq     {box.handle.dseq}")
            print(f"provider {box.handle.provider}")
            print(f"gpu      {box.handle.gpu}")
            print(f"url      {box.handle.url}")
            print(f"price    ${box.handle.usd_hr:.3f}/h   limit {box.handle.hours:g}h")
            return 0

        if args.cmd == "run":
            raw = list(args.command_argv)
            cmd = raw[1:] if raw and raw[0] == "--" else raw
            if not cmd:
                print("barge: run needs a command after --", file=sys.stderr)
                return 2
            spec = _spec(args)
            _check_budget(cfg, spec, args.require_pilot)
            name = args.name or ("run-" + secrets.token_hex(4))
            rc = 1
            with Box(name=name, cfg=cfg, **_box_kwargs(spec)) as box:
                for pair in args.put:
                    local, _, remote = pair.partition(":")
                    box.put(local, remote or None)
                job = box.run("job", job_command(cmd), resume=args.resume)
                rc = job.wait(
                    get=args.get,
                    down=True,
                    every=args.every,
                    unreachable_min=args.unreachable_min,
                )
                if args.json:
                    _json_out({"exit": rc, "receipt": box.receipt})
                else:
                    _receipt(box)
            return rc

        if args.cmd == "jobs" and not args.name:
            out: dict[str, Any] = {}
            errors: dict[str, str] = {}
            for data in State(cfg).all():
                if data.get("closed") or not data.get("url"):
                    continue
                name = str(data.get("name"))
                try:
                    out[name] = Box.attach(name, cfg=cfg).jobs()
                except (BargeError, KeyError) as exc:
                    errors[name] = str(exc)
            if args.json:
                _json_out({"boxes": out, "errors": errors})
            else:
                if not out and not errors:
                    print("no open boxes")
                for box_name, jobs in out.items():
                    print(box_name)
                    for job_name, info in jobs.items():
                        if info.get("running"):
                            state = "running"
                        elif info.get("lost") or info.get("unknown"):
                            state = "lost"
                        else:
                            state = f"exit {info.get('exit')}"
                        print(f"  {job_name:<16} {state}")
                for box_name, message in errors.items():
                    print(f"{box_name}: unreachable, {message}", file=sys.stderr)
            return 6 if errors else 0

        if args.cmd == "cost" and not args.name:
            summary = _spend(cfg)
            if args.json:
                _json_out(summary)
            else:
                _print_spend(summary)
            return 0

        if args.cmd in ("down", "status", "cost") and args.name:
            closed = _closed_record(cfg, args.name)
            if closed is not None and args.cmd in ("down", "status"):
                if args.cmd == "down":
                    if args.json:
                        _json_out({"box": args.name, "closed": True, "already": True})
                    else:
                        print(f"{args.name} is already closed")
                    return 0
                created = float(closed.get("created") or 0)
                ended = float(closed.get("closed") or 0)
                view = {
                    "name": args.name,
                    "dseq": closed.get("dseq"),
                    "state": "closed",
                    "url": closed.get("url") or "",
                    "gpu": closed.get("gpu"),
                    "usd_hr": float(closed.get("usd_hr") or 0),
                    "age_h": round(max(0.0, ended - created) / 3600, 3),
                    "spent_usd": float(closed.get("est_cost_usd") or 0),
                    "restarts": int(closed.get("restarts") or 0),
                    "note": closed.get("note") or "",
                }
                if args.json:
                    _json_out(view)
                else:
                    print(f"box       {view['name']}")
                    print(f"dseq      {view['dseq']}")
                    print(f"state     {view['state']}")
                    print(f"gpu       {view['gpu'] or 'cpu'}")
                    print(f"url       {view['url'] or ''}")
                    print(f"note      {view['note']}")
                return 0
            starting = _starting_record(cfg, args.name)
            if starting is not None:
                if args.cmd == "down":
                    result = Box.stop_starting(args.name, cfg=cfg)
                    if args.json:
                        _json_out(result)
                    else:
                        print(
                            f"closed {args.name} while it was {result['phase']}; "
                            f"billed about ${result['cost_usd']:.4f}"
                        )
                        _print_active(cfg)
                    return 0
                _json_out(_starting_view(starting))
                return 0

        if args.cmd in (
            "put",
            "get",
            "sh",
            "files",
            "logs",
            "job",
            "jobs",
            "kill",
            "wait",
            "cost",
            "status",
            "down",
            "exec",
        ):
            box = Box.attach(args.name, cfg=cfg)
            if args.cmd == "exec":
                job = box.run(args.job, args.command, resume=args.resume)
                if args.json:
                    _json_out({"job": job.name, "box": box.name})
                else:
                    print(f"job {job.name} on {box.name}")
            elif args.cmd == "put":
                n = box.put(args.local, args.remote)
                if args.json:
                    _json_out({"path": args.remote or args.local, "bytes": n})
                else:
                    print(f"put {args.remote or args.local} {n} bytes, checksum ok")
            elif args.cmd == "get":
                n = box.get(args.remote, args.local)
                if args.json:
                    _json_out({"path": args.local or args.remote, "bytes": n})
                else:
                    print(f"got {args.local or args.remote} {n} bytes, checksum ok")
            elif args.cmd == "sh":
                out = box.sh(args.command, timeout=args.timeout)
                if args.json:
                    _json_out(out)
                else:
                    sys.stdout.write(out.get("out", ""))
                    sys.stderr.write(out.get("err", "") or (out.get("error", "") + "\n"))
                return int(out.get("code", 1))
            elif args.cmd == "logs":
                text = box.job(args.job, tail=args.tail).get("log", "")
                if args.json:
                    _json_out({"log": text})
                else:
                    print(text)
            elif args.cmd == "files":
                items = box.files(args.path)
                if args.json:
                    _json_out(
                        {
                            "path": args.path,
                            "files": [{"path": p, "bytes": s} for p, s in items],
                        }
                    )
                else:
                    for path, size in items:
                        print(f"{size:>12} {path}")
            elif args.cmd == "job":
                info = box.job(args.job, tail=args.tail)
                if args.json:
                    _json_out(info)
                else:
                    if info.get("log"):
                        print(info["log"])
                    state = "running" if info.get("running") else f"exit {info.get('exit')}"
                    print(f"job {args.job} {state}")
            elif args.cmd == "jobs":
                _json_out(box.jobs())
            elif args.cmd == "kill":
                box.kill(args.job)
                if args.json:
                    _json_out({"job": args.job, "killed": True})
                else:
                    print(f"killed {args.job} on {box.name}")
            elif args.cmd == "wait":
                job = Job(box, args.job)
                rc = job.wait(
                    get=args.get,
                    down=args.down,
                    every=args.every,
                    unreachable_min=args.unreachable_min,
                )
                if args.down:
                    if args.json:
                        _json_out({"exit": rc, "receipt": box.receipt})
                    else:
                        _receipt(box)
                return rc
            elif args.cmd == "cost":
                cost = box.cost()
                if args.json:
                    _json_out(cost)
                else:
                    print(f"box       {box.name}")
                    print(f"dseq      {cost['dseq']}")
                    print(f"state     {cost['state']}")
                    print(f"gpu       {cost['gpu'] or 'cpu'}")
                    print(f"price     ${cost['usd_hr']:.3f}/h")
                    print(f"spent     ${cost['est_spent_usd']:.4f} so far")
                    print(f"limit     {cost['hours_limit']:g}h")
                    print(f"restarts  {cost['restarts']}")
            elif args.cmd == "status":
                st = box.status()
                view = {
                    "name": box.name,
                    "dseq": box.handle.dseq,
                    "state": st.state,
                    "url": box.handle.url,
                    "gpu": box.handle.gpu,
                    "usd_hr": box.handle.usd_hr,
                    "age_h": st.age_h,
                    "spent_usd": st.spent_usd,
                    "restarts": box.restarts,
                }
                if args.json:
                    _json_out(view)
                else:
                    print(f"box       {view['name']}")
                    print(f"dseq      {view['dseq']}")
                    print(f"state     {view['state']}")
                    print(f"gpu       {view['gpu'] or 'cpu'}")
                    print(f"url       {view['url'] or ''}")
                    print(f"price     ${view['usd_hr']:.3f}/h")
                    print(f"age       {view['age_h']:.2f}h")
                    print(f"spent     ${view['spent_usd']:.4f}")
                    print(f"restarts  {view['restarts']}")
            elif args.cmd == "down":
                box.down()
                if args.json:
                    _json_out(box.receipt)
                else:
                    _receipt(box)
                    _print_active(cfg)
            return 0

        if args.cmd == "login":
            result = onboarding.login(cfg)
            if args.json:
                _json_out(result)
            else:
                print(f"key valid, balance ${result['balance_usd'] or 0:.2f}")
                print("stored in the OS keychain" if result["stored"] else "using AKASH_API_KEY")
            return 0

        if args.cmd == "doctor":
            result = onboarding.doctor(cfg)
            if args.json:
                _json_out(result)
                return 0 if result["key_valid"] and not result["next"] else 1
            line = f"barge {result['version']}"
            if result.get("update_available"):
                line += f"  ({result['latest_version']} available, run `barge update`)"
            print(line)
            print(f"key        {result['key_source']}  {'ok' if result['key_valid'] else 'not ok'}")
            if result["balance_usd"] is not None:
                print(f"balance    ${result['balance_usd']:.2f}")
            print(f"network    {'ok' if result['network'] else 'not ok'}")
            print(f"active     {result['active']} on the account, {result['ours']} tracked")
            if result["next"]:
                print("next:")
                for step in result["next"]:
                    print(f"  {step}")
            else:
                print("next: run `barge demo`")
            return 0 if result["key_valid"] and not result["next"] else 1

        if args.cmd == "skill":
            written = onboarding.skill_install(Path(args.path), args.force)
            if args.json:
                _json_out(written)
            else:
                for key, value in written.items():
                    print(f"{key}: {value}")
            return 0

        if args.cmd == "demo":
            result = onboarding.demo(cfg)
            if args.json:
                _json_out(result)
            else:
                kind = "trial GPU" if result["trial_gpu"] else "CPU"
                print(f"{kind}  {result['gpu']}  {result['provider']}")
                print(f"exit    {result['exit']}")
                print(f"cost    ${result['cost_usd']:.4f} list price")
                print(f"paid    {FUNDING.get(result['funding'], result['funding'])}")
                print(f"output  {result['output'].strip()}")
            return 0 if result["exit"] == 0 else 4

        if args.cmd == "update":
            info = onboarding.update(cfg, check=args.check, quiet=args.json)
            if args.json:
                _json_out(info)
            return int(info["exit"])

        if args.cmd == "uninstall":
            if not args.yes:
                extra = " and local state" if args.purge else ""
                print("this removes the keychain entry" + extra)
                print("rerun with --yes")
                return 2
            result = onboarding.uninstall(cfg, args.purge)
            if args.json:
                _json_out(result)
            else:
                print(f"keyring removed: {result['keyring_removed']}")
                print(f"state removed:   {result['state_removed']}")
                print("package left installed; remove it with `pip uninstall runbarge`")
            return 0

        if args.cmd == "ls":
            _print_active(cfg, json_out=args.json)
            return 0

        if args.cmd == "gc":
            state = State(cfg)
            backend = AkashBackend(cfg)
            owned = {
                str(d.get("run_id"))
                for d in state.all()
                if not d.get("closed") and d.get("url") and d.get("run_id")
            }
            intents = {
                str(d.get("run_id")): d
                for d in state.intents()
                if not d.get("closed") and d.get("run_id")
            }
            result = backend.reconcile(cfg.installation_id, owned, intents, apply=args.yes)
            say = (lambda *a: print(*a, file=sys.stderr)) if args.json else print
            for dseq in result["closed"]:
                say(f"closed orphan {dseq}")
            for dseq in result["orphans"]:
                say(f"would close orphan {dseq}")
            for dseq in result["unknown"]:
                say(f"barge deployment {dseq} has a redacted tag, owner unknown; not closing")
            for tag in result["foreign"]:
                say(f"foreign {tag}")
            now = time.time()
            victims = [
                d
                for d in state.all()
                if not d.get("closed")
                and d.get("url")
                and now > float(d.get("created", 0)) + float(d.get("hours", 0)) * 3600 + 120
            ]
            if not victims:
                if args.json:
                    _json_out(
                        {
                            "closed": result["closed"],
                            "unknown": result["unknown"],
                            "foreign": result["foreign"],
                            "victims": [],
                        }
                    )
                else:
                    print("nothing past its deadline")
                return 0
            if not args.yes:
                plan = [d.get("name") for d in victims]
                if args.json:
                    _json_out(
                        {
                            "closed": result["closed"],
                            "unknown": result["unknown"],
                            "foreign": result["foreign"],
                            "would_close": plan,
                        }
                    )
                else:
                    print("would close (rerun with --yes):")
                    for d in victims:
                        print(
                            f"  {d.get('name')} dseq={d.get('dseq')} provider={d.get('provider')}"
                        )
                return 0
            closed = []
            for data in victims:
                box = Box.attach(data["name"], cfg=cfg)
                box.close(note="gc: past deadline")
                closed.append(data["name"])
                print(f"closed {data['name']} dseq={data.get('dseq')}")
            if args.json:
                _json_out(
                    {
                        "closed": result["closed"],
                        "unknown": result["unknown"],
                        "foreign": result["foreign"],
                        "closed_now": closed,
                    }
                )
            else:
                _print_active(cfg)
            return 0

        if args.cmd == "ledger":
            rows = ledger_mod.read(cfg.ledger_path)
            if args.providers:
                stats = ledger_mod.provider_stats(rows)
                if args.json:
                    _json_out(stats)
                    return 0
                print(
                    f"{'provider':24s} {'boxes':>5s} {'ok':>4s} {'fail':>4s} "
                    f"{'ready_s':>8s} {'re/h':>6s} {'$/h':>7s} {'real$/h':>8s}"
                )
                for s in stats:
                    print(
                        f"{s['provider'][:24]:24s} {s['boxes']:5d} {s['started']:4d} "
                        f"{s['start_failed']:4d} {s['ready_s_median']:8.1f} "
                        f"{s['restart_per_hour']:6.2f} {s['usd_hr_median']:7.3f} "
                        f"{s['real_usd_hr']:8.3f}"
                    )
                return 0
            if args.json:
                _json_out(rows)
            else:
                for row in rows:
                    when = time.strftime(
                        "%Y-%m-%d %H:%M", time.gmtime(float(row.get("created") or 0))
                    )
                    print(
                        f"{when} "
                        f"{str(row.get('id'))[:14]:14s} {str(row.get('provider'))[:24]:24s} "
                        f"${float(row.get('est_cost_usd') or 0):.3f} "
                        f"restarts={row.get('restarts', 0)}"
                    )
            return 0

        if args.cmd == "mcp":
            from .mcp_server import serve

            return serve(cfg)

    except (NoBid, StartFailed, SetupFailed, Cancelled, BudgetError, Unreachable) as exc:
        print(f"barge: {_explain(exc)}", file=sys.stderr)
        return 4
    except JobLost as exc:
        print(f"barge: {_explain(exc)}", file=sys.stderr)
        return 3
    except CloseFailed as exc:
        print(f"barge: {_explain(exc)}", file=sys.stderr)
        return 5
    except OSError as exc:
        print(f"barge: {exc}", file=sys.stderr)
        return 2
    except (AkashError, BoxError, BargeError) as exc:
        print(f"barge: {_explain(exc)}", file=sys.stderr)
        return 2
    except KeyError as exc:
        print(f"barge: {_explain(exc)}", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"barge: {_explain(exc)}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    return 0


def _spend(cfg: Config) -> dict[str, Any]:
    actual: dict[str, float] = {}
    days: dict[str, float] = {}
    try:
        actual, days = AkashBackend(cfg).spend()
    except Exception as exc:
        print(f"could not read Akash spend, showing estimates: {exc}", file=sys.stderr)
    open_boxes = [d for d in State(cfg).all() if not d.get("closed")]
    return ledger_mod.spend_summary(
        ledger_mod.read(cfg.ledger_path), open_boxes, time.time(), actual, days
    )


def _print_spend(summary: dict[str, Any]) -> None:
    print(f"today      ${summary['today_usd']:.4f}")
    print(f"7 days     ${summary['week_usd']:.4f}")
    print(f"never ran  ${summary['never_ready_usd']:.4f}  (boxes that never got ready)")
    if summary["account_today_usd"] is not None:
        print(
            f"Akash says all installs plus Console activity spent "
            f"${summary['account_today_usd']:.2f} today, "
            f"${summary['account_week_usd']:.2f} this week"
        )
    for box in summary["open"]:
        print(
            f"open       {box['box']}  {box['phase']}  ${box['usd_hr']:.3f}/h  "
            f"${box['so_far_usd']:.4f} so far"
        )
    for item in summary["items"][-15:]:
        paid = item["actual_usd"] if item["actual_usd"] is not None else item["est_usd"]
        tag = "billed" if item["actual_usd"] is not None else "est."
        print(
            f"  {item['day']}  {item['box']!s:16s} {item['kind']:7s} "
            f"${paid:.4f} {tag}  {item['note']}"
        )


def _closed_record(cfg: Config, name: str) -> dict[str, Any] | None:
    state = State(cfg)
    if not state.exists(name):
        return None
    data = state.load(name)
    return data if data.get("closed") else None


def _starting_record(cfg: Config, name: str) -> dict[str, Any] | None:
    state = State(cfg)
    if not state.exists(name):
        return None
    data = state.load(name)
    if data.get("closed") or data.get("url"):
        return None
    return data


def _starting_view(data: dict[str, Any]) -> dict[str, Any]:
    now = time.time()
    leased = float(data.get("leased_at") or 0)
    usd_hr = float(data.get("usd_hr") or 0)
    return {
        "name": data.get("name"),
        "dseq": data.get("dseq"),
        "state": data.get("phase", "creating"),
        "provider": data.get("provider") or None,
        "gpu": data.get("gpu") or None,
        "usd_hr": usd_hr,
        "starting_for_s": round(now - float(data.get("created") or now)),
        "spent_usd": round(usd_hr * (now - leased) / 3600, 4) if leased else 0.0,
        "pid": data.get("pid"),
        "process_alive": State.pid_alive(data.get("pid"), str(data.get("proc_start") or "")),
        "next": (
            f"barge down {data.get('name')} stops it now"
            if State.pid_alive(data.get("pid"), str(data.get("proc_start") or ""))
            else f"the starter is gone; barge down {data.get('name')} closes it and frees the name"
        ),
    }


def _print_active(cfg: Config, json_out: bool = False) -> None:
    state = State(cfg)
    records = state.all()
    open_records = [d for d in records if not d.get("closed")]
    chain: dict[str, str] = {}
    tags: dict[str, str] = {}
    try:
        backend = AkashBackend(cfg)
        for data in open_records:
            dseq = str(data.get("dseq") or "")
            if dseq:
                chain[dseq] = backend.deployment_state(dseq)
        ours = {str(d.get("dseq")) for d in open_records}
        for handle in backend.list_active():
            if handle.dseq not in ours:
                tags[handle.dseq] = backend.tag(handle.dseq)
    except Exception as exc:
        print(f"could not check Akash, showing local records only: {exc}", file=sys.stderr)
    live = {
        str(d.get("run_id"))
        for d in open_records
        if d.get("run_id") and state.lock_held(str(d.get("run_id")))
    }
    found = inventory(open_records, chain, tags, cfg.installation_id, live, time.time())
    for name in found.close_locally:
        state.close(name, closed=time.time(), note="closed on Akash")
    rows = found.rows
    if json_out:
        _json_out(
            {
                "boxes": [row.__dict__ for row in rows],
                "fixed_stale_records": found.close_locally,
                "ours_open": sum(1 for r in rows if r.name),
                "untracked_active_dseq": [r.dseq for r in rows if not r.name],
            }
        )
        return
    for name in found.close_locally:
        print(f"{name}: Akash says it is closed; marked closed here, the name is free")
    if not rows:
        print("no open boxes")
        return
    print(f"{'box':16s} {'dseq':16s} {'state':9s} {'gpu':8s} {'price and spend':28s} owner")
    for row in rows:
        label = row.name or "-"
        money = f"${row.usd_hr:.3f}/h ${row.spent_usd:.4f} so far" if row.usd_hr else ""
        print(f"{label:16s} {row.dseq:16s} {row.phase:9s} {row.gpu:8s} {money:28s} {row.owner}")
    print(f"\n{sum(1 for row in rows if row.name)} open on this machine")


if __name__ == "__main__":
    raise SystemExit(main())
