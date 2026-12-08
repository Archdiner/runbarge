from __future__ import annotations

import argparse
import json
import secrets
import shlex
import signal
import sys
import time
from typing import Any

from . import __version__
from .backends.akash import AkashBackend
from .backends.base import DEFAULT_GPU_MODELS, BoxSpec
from .config import Config, load_config
from .core import ledger as ledger_mod
from .core.job import Box, Job
from .core.state import State
from .errors import (
    AkashError,
    BargeError,
    BoxError,
    BudgetError,
    JobLost,
    NoBid,
    StartFailed,
    Unreachable,
)


def _json_out(obj: Any) -> None:
    print(json.dumps(obj, indent=1, sort_keys=True))


def _add_box_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--gpu", default=",".join(DEFAULT_GPU_MODELS), help="comma list, or 'any'")
    p.add_argument("--gpus", type=int, default=1, help="0 for a CPU-only box")
    p.add_argument("--cpu", type=float, default=8.0)
    p.add_argument("--mem", default="48Gi")
    p.add_argument("--disk", default="60Gi")
    p.add_argument("--persist", default="", help="persistent /w size, e.g. 50Gi; survives restarts")
    p.add_argument("--image", default=None)
    p.add_argument("--setup", default="", help="shell run before the box agent starts")
    p.add_argument("--hours", type=float, default=3.0, help="hard runtime limit")
    p.add_argument("--max-usd-hr", type=float, default=1.0)
    p.add_argument(
        "--max-uact", type=int, default=0, help="SDL ceiling; 0 derives it from --max-usd-hr"
    )
    p.add_argument("--deny", default="", help="comma list of providers to never lease")
    p.add_argument("--retries", type=int, default=2)
    p.add_argument(
        "--start-timeout", type=float, default=0, help="minutes; 0 uses the config default"
    )
    p.add_argument("--budget", type=float, default=None, help="total USD cap for this box")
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
    _add_box_args(u)
    u.add_argument("--dry-run", action="store_true", help="print the SDL and stop")

    r = sub.add_parser("run", help="one-shot: up, put, run, wait, get, down")
    r.add_argument("--name", default=None)
    r.add_argument("--put", action="append", default=[], metavar="LOCAL[:REMOTE]")
    r.add_argument("--get", action="append", default=[], metavar="REMOTE[:LOCAL]")
    r.add_argument("--resume", action="store_true")
    r.add_argument("--every", type=float, default=60.0)
    r.add_argument("--unreachable-min", type=float, default=20.0)
    _add_box_args(r)
    r.add_argument("command_argv", nargs=argparse.REMAINDER)

    x = sub.add_parser("put")
    x.add_argument("name")
    x.add_argument("local")
    x.add_argument("remote", nargs="?", default=None)

    x = sub.add_parser("exec", help="start a background job on an existing box")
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

    x = sub.add_parser("logs")
    x.add_argument("name")
    x.add_argument("job")
    x.add_argument("--tail", type=int, default=4000)

    x = sub.add_parser("job")
    x.add_argument("name")
    x.add_argument("job")
    x.add_argument("--tail", type=int, default=4000)

    x = sub.add_parser("jobs")
    x.add_argument("name")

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

    for name in ("cost", "status", "down"):
        x = sub.add_parser(name)
        x.add_argument("name")

    sub.add_parser("ls", help="active deployments on the account")
    g = sub.add_parser("gc", help="close tracked boxes past their deadline")
    g.add_argument("--yes", action="store_true")
    led = sub.add_parser("ledger")
    led.add_argument("--providers", action="store_true")

    sub.add_parser("mcp", help="run the MCP server on stdio")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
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

    try:
        if args.cmd == "quote":
            spec = _spec(args)
            offers = AkashBackend(cfg).quote(spec)
            if args.json:
                _json_out([o.to_dict() for o in offers])
            else:
                for o in offers:
                    tag = "  denied" if o.provider in spec.deny_providers else ""
                    print(f"  bid {o.provider}  {o.gpu_model:<14} ~${o.usd_hr:.3f}/h{tag}")
            if not offers:
                print("no bids", file=sys.stderr)
                return 4
            return 0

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
            print(f"id       {box.name}")
            print(f"dseq     {box.handle.dseq}")
            print(f"provider {box.handle.provider}")
            print(f"url      {box.handle.url}")
            print(f"price    ${box.handle.usd_hr:.3f}/h   limit {box.handle.hours:g}h")
            return 0

        if args.cmd == "run":
            raw = list(args.command_argv)
            had_dash = bool(raw and raw[0] == "--")
            cmd = raw[1:] if had_dash else raw
            if not cmd:
                print("barge: run needs a command after --", file=sys.stderr)
                return 2

            if not had_dash and len(cmd) >= 3 and State(cfg).exists(cmd[0]):
                data = State(cfg).load(cmd[0])
                if not data.get("closed"):
                    box = Box.attach(cmd[0], cfg=cfg)
                    for pair in args.put:
                        local, _, remote = pair.partition(":")
                        box.put(local, remote or None)
                    if args.get:
                        print(
                            "barge: --get belongs to `barge wait` for an existing box",
                            file=sys.stderr,
                        )
                    job = box.run(cmd[1], shlex.join(cmd[2:]), resume=args.resume)
                    print(f"job {job.name} on {box.name}")
                    return 0

            spec = _spec(args)
            _check_budget(cfg, spec, args.require_pilot)
            name = args.name or ("run-" + secrets.token_hex(4))
            rc = 1
            with Box(name=name, cfg=cfg, **_box_kwargs(spec)) as box:
                for pair in args.put:
                    local, _, remote = pair.partition(":")
                    box.put(local, remote or None)
                job = box.run("job", shlex.join(cmd), resume=args.resume)
                rc = job.wait(
                    get=args.get,
                    down=True,
                    every=args.every,
                    unreachable_min=args.unreachable_min,
                )
            return rc

        if args.cmd in (
            "put",
            "get",
            "sh",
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
                print(f"job {job.name} on {box.name}")
            elif args.cmd == "put":
                n = box.put(args.local, args.remote)
                print(f"put {args.remote or args.local} {n} bytes, checksum ok")
            elif args.cmd == "get":
                n = box.get(args.remote, args.local)
                print(f"got {args.local or args.remote} {n} bytes, checksum ok")
            elif args.cmd == "sh":
                out = box.sh(args.command, timeout=args.timeout)
                sys.stdout.write(out.get("out", ""))
                sys.stderr.write(out.get("err", "") or (out.get("error", "") + "\n"))
                return int(out.get("code", 1))
            elif args.cmd == "logs":
                print(box.job(args.job, tail=args.tail).get("log", ""))
            elif args.cmd == "job":
                info = box.job(args.job, tail=args.tail)
                log = info.pop("log", "")
                _json_out(info)
                print(log)
            elif args.cmd == "jobs":
                _json_out(box.jobs())
            elif args.cmd == "kill":
                print(box.kill(args.job))
            elif args.cmd == "wait":
                job = Job(box, args.job)
                return job.wait(
                    get=args.get,
                    down=args.down,
                    every=args.every,
                    unreachable_min=args.unreachable_min,
                )
            elif args.cmd == "cost":
                _json_out(box.cost())
            elif args.cmd == "status":
                st = box.status()
                _json_out(
                    {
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
                )
            elif args.cmd == "down":
                box.down()
                print(f"closed {args.name}")
                _print_active(cfg)
            return 0

        if args.cmd == "ls":
            _print_active(cfg, json_out=args.json)
            return 0

        if args.cmd == "gc":
            state = State(cfg)
            backend = AkashBackend(cfg)
            owned = {
                str(d.get("run_id")) for d in state.all() if not d.get("closed") and d.get("run_id")
            }
            intents = {
                str(d.get("run_id"))
                for d in state.intents()
                if not d.get("closed") and d.get("run_id")
            }
            orphans = backend.reconcile(owned, intents)
            for dseq in orphans:
                print(f"closed orphan {dseq}")
            now = time.time()
            victims = [
                d
                for d in state.all()
                if not d.get("closed")
                and now > float(d.get("created", 0)) + float(d.get("hours", 0)) * 3600 + 120
            ]
            if not victims:
                print("nothing past its deadline")
                return 0
            if not args.yes:
                print("would close (rerun with --yes):")
                for d in victims:
                    print(f"  {d.get('name')} dseq={d.get('dseq')} provider={d.get('provider')}")
                return 0
            for data in victims:
                box = Box.attach(data["name"], cfg=cfg)
                box.close(note="gc: past deadline")
                print(f"closed {data['name']} dseq={data.get('dseq')}")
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

    except (NoBid, StartFailed, BudgetError, Unreachable) as exc:
        print(f"barge: {exc}", file=sys.stderr)
        return 4
    except JobLost as exc:
        print(f"barge: {exc}", file=sys.stderr)
        return 3
    except (AkashError, BoxError, BargeError) as exc:
        print(f"barge: {exc}", file=sys.stderr)
        return 2
    except KeyError as exc:
        print(f"barge: {exc}", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"barge: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    return 0


def _print_active(cfg: Config, json_out: bool = False) -> None:
    tracked = State(cfg).all()
    tracked_dseqs = {str(d.get("dseq")) for d in tracked if not d.get("closed")}
    active = []
    try:
        active = AkashBackend(cfg).list_active()
    except Exception as exc:
        print(f"could not list deployments: {exc}", file=sys.stderr)
    untracked = [h.dseq for h in active if h.dseq not in tracked_dseqs]
    if json_out:
        _json_out(
            {
                "tracked": [
                    {
                        "name": d.get("name"),
                        "dseq": d.get("dseq"),
                        "state": "closed" if d.get("closed") else "open",
                        "url": d.get("url"),
                    }
                    for d in tracked
                ],
                "untracked_active_dseq": untracked,
            }
        )
        return
    if not tracked and not active:
        print("no boxes")
        return
    for d in tracked:
        state = "closed" if d.get("closed") else "open"
        print(f"{d.get('name')!s:16s} dseq={d.get('dseq')!s:16s} {state:6s} {d.get('url') or ''}")
    if untracked:
        print("untracked active deployments (not touched by gc):")
        for dseq in untracked:
            print(f"  dseq={dseq}")


if __name__ == "__main__":
    raise SystemExit(main())
