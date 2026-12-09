from __future__ import annotations

import json
import sys
import time

from . import __version__
from .backends.akash import AkashBackend
from .backends.base import DEFAULT_GPU_MODELS, BoxSpec
from .config import Config
from .core import ledger as ledger_mod
from .core.job import Box, Job
from .core.state import State

SPEC_PROPS = {
    "gpu": {"type": "string", "description": "comma list, or 'any'"},
    "gpus": {"type": "integer", "default": 1},
    "cpu": {"type": "number", "default": 8},
    "mem": {"type": "string", "default": "48Gi"},
    "disk": {"type": "string", "default": "60Gi"},
    "persist": {"type": "string"},
    "image": {"type": "string"},
    "setup": {"type": "string"},
    "hours": {"type": "number", "default": 3},
    "max_usd_hr": {"type": "number", "default": 1.0},
    "max_uact": {"type": "integer"},
    "deny": {"type": "string"},
    "retries": {"type": "integer", "default": 2},
    "budget": {"type": "number"},
}

TOOLS = [
    {
        "name": "quote",
        "description": "Show the bids this request would get, then close. Costs nothing.",
        "inputSchema": {"type": "object", "properties": SPEC_PROPS},
    },
    {
        "name": "up",
        "description": "Rent a box and wait until /health answers. Refuses over the daily budget.",
        "inputSchema": {
            "type": "object",
            "required": ["name"],
            "properties": {"name": {"type": "string"}, **SPEC_PROPS},
        },
    },
    {
        "name": "put",
        "description": "Upload a local file to /w on the box.",
        "inputSchema": {
            "type": "object",
            "required": ["name", "local"],
            "properties": {
                "name": {"type": "string"},
                "local": {"type": "string"},
                "remote": {"type": "string"},
            },
        },
    },
    {
        "name": "get",
        "description": "Download a file from /w on the box.",
        "inputSchema": {
            "type": "object",
            "required": ["name", "remote"],
            "properties": {
                "name": {"type": "string"},
                "remote": {"type": "string"},
                "local": {"type": "string"},
            },
        },
    },
    {
        "name": "sh",
        "description": "Run a short command (under about 50 s) and return stdout, stderr and code.",
        "inputSchema": {
            "type": "object",
            "required": ["name", "cmd"],
            "properties": {
                "name": {"type": "string"},
                "cmd": {"type": "string"},
                "timeout_s": {"type": "number", "default": 50},
            },
        },
    },
    {
        "name": "run_job",
        "description": "Start a background job. Set wait=false to return immediately.",
        "inputSchema": {
            "type": "object",
            "required": ["name", "job", "cmd"],
            "properties": {
                "name": {"type": "string"},
                "job": {"type": "string"},
                "cmd": {"type": "string"},
                "resume": {"type": "boolean", "default": False},
                "wait": {"type": "boolean", "default": False},
                "timeout_s": {"type": "number", "default": 3600},
            },
        },
    },
    {
        "name": "job_status",
        "description": "Job state, exit code and the last part of the log.",
        "inputSchema": {
            "type": "object",
            "required": ["name", "job"],
            "properties": {
                "name": {"type": "string"},
                "job": {"type": "string"},
                "tail": {"type": "integer", "default": 4000},
            },
        },
    },
    {
        "name": "wait_job",
        "description": "Block until a job ends; optionally fetch outputs and close the box.",
        "inputSchema": {
            "type": "object",
            "required": ["name", "job"],
            "properties": {
                "name": {"type": "string"},
                "job": {"type": "string"},
                "get": {"type": "array", "items": {"type": "string"}},
                "down": {"type": "boolean", "default": False},
                "timeout_min": {"type": "number", "default": 60},
            },
        },
    },
    {
        "name": "cost",
        "description": "Price per hour, age, estimated spend and escrow for a box.",
        "inputSchema": {
            "type": "object",
            "required": ["name"],
            "properties": {"name": {"type": "string"}},
        },
    },
    {
        "name": "down",
        "description": "Close a box. Run list_active afterwards.",
        "inputSchema": {
            "type": "object",
            "required": ["name"],
            "properties": {"name": {"type": "string"}},
        },
    },
    {
        "name": "list_active",
        "description": "Everything active on the account, including boxes we did not create.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _spec(args: dict) -> BoxSpec:
    gpu = str(args.get("gpu") or ",".join(DEFAULT_GPU_MODELS))
    models = (
        ["any"]
        if gpu.strip().lower() == "any"
        else [x.strip() for x in gpu.split(",") if x.strip()]
    )
    return BoxSpec(
        gpu_models=models,
        gpus=int(args.get("gpus", 1)),
        cpu=float(args.get("cpu", 8)),
        mem=str(args.get("mem", "48Gi")),
        disk=str(args.get("disk", "60Gi")),
        persist=args.get("persist"),
        image=args.get("image") or BoxSpec.image,
        setup=str(args.get("setup", "")),
        hours=float(args.get("hours", 3)),
        max_usd_hr=float(args.get("max_usd_hr", 1.0)),
        max_uact=args.get("max_uact"),
        deny_providers=[x.strip() for x in str(args.get("deny", "")).split(",") if x.strip()],
        budget_usd=args.get("budget"),
        retries=int(args.get("retries", 2)),
    )


def _check_budget(cfg: Config, spec: BoxSpec) -> None:
    if cfg.budget_usd_per_day is None:
        return
    spent = ledger_mod.today_usd(cfg.ledger_path)
    live = 0.0
    for data in State(cfg).all():
        if data.get("closed"):
            continue
        left = max(
            0.0, float(data.get("created", 0)) + float(data.get("hours", 0)) * 3600 - time.time()
        )
        live += float(data.get("usd_hr", 0)) * left / 3600
    if spent + live + spec.worst_case_usd > cfg.budget_usd_per_day:
        raise RuntimeError(
            f"worst case ${spec.worst_case_usd:.2f} + ${spent + live:.2f} committed today "
            f"> daily budget ${cfg.budget_usd_per_day:.2f}"
        )


def call_tool(name: str, args: dict, cfg: Config):
    if name == "quote":
        spec = _spec(args)
        backend = AkashBackend(cfg)
        offers = backend.quote(spec)
        if offers:
            return [o.to_dict() for o in offers]
        found = backend.explain(spec, offers, set(spec.deny_providers))
        return {"offers": [], "reasons": found.reasons, "next": found.next_steps}

    if name == "up":
        spec = _spec(args)
        _check_budget(cfg, spec)
        box = Box(name=args["name"], cfg=cfg, **_kwargs(spec))
        box.open()
        assert box.handle is not None
        return {
            "name": box.name,
            "dseq": box.handle.dseq,
            "provider": box.handle.provider,
            "url": box.handle.url,
            "usd_hr": box.handle.usd_hr,
            "hours": box.handle.hours,
        }

    if name == "put":
        box = Box.attach(args["name"], cfg=cfg)
        return {"bytes": box.put(args["local"], args.get("remote"))}

    if name == "get":
        box = Box.attach(args["name"], cfg=cfg)
        return {"bytes": box.get(args["remote"], args.get("local"))}

    if name == "sh":
        box = Box.attach(args["name"], cfg=cfg)
        return box.sh(args["cmd"], timeout=float(args.get("timeout_s", 50)))

    if name == "run_job":
        box = Box.attach(args["name"], cfg=cfg)
        job = box.run(args["job"], args["cmd"], resume=bool(args.get("resume")))
        if args.get("wait"):
            rc = job.wait(unreachable_min=float(args.get("timeout_s", 3600)) / 60)
            return {"job": job.name, "exit": rc, "log": job.logs(8000)}
        return {"job": job.name, "running": True}

    if name == "job_status":
        box = Box.attach(args["name"], cfg=cfg)
        info = box.job(args["job"], tail=int(args.get("tail", 4000)))
        return {k: v for k, v in info.items() if k != "log"} | {"log": info.get("log", "")}

    if name == "wait_job":
        box = Box.attach(args["name"], cfg=cfg)
        rc = Job(box, args["job"]).wait(
            get=args.get("get") or [],
            down=bool(args.get("down")),
            every=30,
            unreachable_min=float(args.get("timeout_min", 60)),
        )
        return {"job": args["job"], "exit": rc}

    if name == "cost":
        return Box.attach(args["name"], cfg=cfg).cost()

    if name == "down":
        Box.attach(args["name"], cfg=cfg).down()
        return {"closed": args["name"]}

    if name == "list_active":
        tracked = State(cfg).all()
        active = AkashBackend(cfg).list_active()
        open_dseqs = {str(d.get("dseq")) for d in tracked if not d.get("closed")}
        return {
            "tracked": [
                {
                    "name": d.get("name"),
                    "dseq": d.get("dseq"),
                    "state": "closed" if d.get("closed") else "open",
                }
                for d in tracked
            ],
            "untracked_active_dseq": [h.dseq for h in active if h.dseq not in open_dseqs],
        }

    raise ValueError(f"unknown tool {name}")


def _kwargs(spec: BoxSpec) -> dict:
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


def _reply(obj: dict) -> None:
    raw = json.dumps(obj).encode()
    sys.stdout.buffer.write(f"Content-Length: {len(raw)}\r\n\r\n".encode())
    sys.stdout.buffer.write(raw)
    sys.stdout.buffer.flush()


def _read(stream) -> dict | None:
    line = stream.readline()
    if not line:
        return None
    if line.lstrip().startswith(b"{"):
        return json.loads(line)
    headers = {}
    while line not in (b"\r\n", b"\n", b""):
        key, _, value = line.decode("latin-1").partition(":")
        headers[key.strip().lower()] = value.strip()
        line = stream.readline()
    length = int(headers.get("content-length", "0"))
    if not length:
        return None
    return json.loads(stream.read(length))


def serve(cfg: Config) -> int:
    stream = sys.stdin.buffer
    while True:
        try:
            msg = _read(stream)
        except Exception:
            return 2
        if msg is None:
            return 0
        method = msg.get("method")
        mid = msg.get("id")
        if method == "initialize":
            _reply(
                {
                    "jsonrpc": "2.0",
                    "id": mid,
                    "result": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "barge", "version": __version__},
                    },
                }
            )
        elif method in ("notifications/initialized", "initialized"):
            continue
        elif method == "ping":
            _reply({"jsonrpc": "2.0", "id": mid, "result": {}})
        elif method == "tools/list":
            _reply({"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            params = msg.get("params") or {}
            try:
                out = call_tool(params.get("name"), params.get("arguments") or {}, cfg)
                text = json.dumps(out, indent=1, sort_keys=True)
                _reply(
                    {
                        "jsonrpc": "2.0",
                        "id": mid,
                        "result": {"content": [{"type": "text", "text": text}], "isError": False},
                    }
                )
            except Exception as exc:
                _reply(
                    {
                        "jsonrpc": "2.0",
                        "id": mid,
                        "result": {
                            "content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}],
                            "isError": True,
                        },
                    }
                )
        elif mid is not None:
            _reply(
                {
                    "jsonrpc": "2.0",
                    "id": mid,
                    "error": {"code": -32601, "message": f"unknown method {method}"},
                }
            )
