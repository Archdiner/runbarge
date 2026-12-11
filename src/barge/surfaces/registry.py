from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from ..kernel.outcome import Kind
from ..kernel.spec import DEFAULT_GPU_MODELS


@dataclass(frozen=True)
class Arg:
    name: str
    kind: str = "str"
    flag: str | None = None
    required: bool = False
    default: Any = None
    help: str = ""
    many: bool = False
    rest: bool = False
    experimental: bool = False

    @property
    def positional(self) -> bool:
        return self.flag is None and not self.rest

    def schema(self) -> dict[str, Any]:
        base = {"str": "string", "int": "integer", "float": "number", "bool": "boolean"}[self.kind]
        out: dict[str, Any] = (
            {"type": "array", "items": {"type": base}} if self.many else {"type": base}
        )
        if self.help:
            out["description"] = self.help
        if self.default is not None and not self.many:
            out["default"] = self.default
        return out


@dataclass(frozen=True)
class Command:
    verb: str
    help: str
    mode: str
    args: tuple[Arg, ...] = ()
    outcomes: tuple[Kind, ...] = (Kind.OK,)
    rents: bool = False
    mcp: str | None = None
    data_keys: tuple[str, ...] = ()
    interactive: bool = False
    experimental: bool = False

    def input_schema(self, *, include_experimental: bool = False) -> dict[str, Any]:
        visible = [a for a in self.args if include_experimental or not a.experimental]
        props = {a.name: a.schema() for a in visible}
        required = [a.name for a in visible if a.required]
        return {"type": "object", "properties": props, "required": required}


BOX_SPEC: tuple[Arg, ...] = (
    Arg(
        "gpu",
        flag="--gpu",
        default=",".join(DEFAULT_GPU_MODELS),
        help="comma list, or 'any' for every nvidia card listed now",
    ),
    Arg("gpus", "int", "--gpus", default=1, help="0 for a CPU-only box"),
    Arg("cpu", "float", "--cpu", default=8.0),
    Arg("mem", flag="--mem", default="48Gi"),
    Arg("disk", flag="--disk", default="60Gi"),
    Arg("persist", flag="--persist", default="", help="persistent /w size, e.g. 50Gi"),
    Arg("image", flag="--image", default=""),
    Arg(
        "preset",
        flag="--preset",
        default="",
        help="image preset: vllm, pytorch, pytorch-devel, or whisper",
    ),
    Arg("setup", flag="--setup", default=""),
    Arg("hours", "float", "--hours", default=3.0, help="hard runtime limit"),
    Arg("max_uact", "int", "--max-uact", default=0),
    Arg("deny", flag="--deny", default="", help="comma list of providers to skip"),
    Arg("retries", "int", "--retries", default=2),
    Arg("start_timeout", "float", "--start-timeout", default=0.0, help="minutes"),
    Arg(
        "budget", "float", "--budget", help="hard total in USD for this box, all attempts included"
    ),
    Arg("require_pilot", "bool", "--require-pilot", default=False),
)

CAP_REQUIRED = Arg(
    "max_usd_hr", "float", "--max-usd-hr", required=True, help="highest price per hour to accept"
)
CAP_OPTIONAL = Arg(
    "max_usd_hr", "float", "--max-usd-hr", default=1.0, help="highest price per hour to accept"
)
NAME = Arg("name", required=True, help="box name")
JOB = Arg("job", required=True, help="job name")
WAIT_ARGS = (
    Arg("get", flag="--get", many=True, help="REMOTE[:LOCAL] to fetch after the job ends"),
    Arg("every", "float", "--every", default=60.0, help="seconds between checks"),
    Arg("unreachable_min", "float", "--unreachable-min", default=20.0),
    Arg(
        "keep_on_fail",
        "bool",
        "--keep-on-fail",
        default=False,
        help="keep the box open on job failure instead of closing",
    ),
)
START_FAILURES = (
    Kind.NO_OFFER,
    Kind.START_FAILED,
    Kind.CANCELLED,
    Kind.BUDGET_EXCEEDED,
    Kind.AKASH_REJECTED,
    Kind.CLOSE_UNCONFIRMED,
    Kind.BOX_UNREACHABLE,
    Kind.INVALID_INPUT,
    Kind.CORRUPT_STATE,
)
ATTACH_FAILURES = (Kind.NOT_FOUND, Kind.BOX_UNREACHABLE, Kind.INVALID_INPUT, Kind.CORRUPT_STATE)
JOB_ENDINGS = (
    Kind.JOB_FAILED,
    Kind.JOB_LOST,
    Kind.BOX_UNREACHABLE,
    Kind.DOWNLOAD_FAILED,
    Kind.BUDGET_EXCEEDED,
    Kind.CLOSE_UNCONFIRMED,
)

_COMMANDS: tuple[Command, ...] = (
    Command(
        "inventory",
        "fast read-only GPU market prices and provider free capacity (no deployment)",
        "read",
        (
            Arg(
                "gpu",
                flag="--gpu",
                default="",
                help="comma list of GPU models to filter, e.g. a100,h100 or a100:80Gi",
            ),
            Arg(
                "max_usd_hr",
                "float",
                "--max-usd-hr",
                default=0.0,
                help="optional max USD/hr filter on reported market prices",
            ),
        ),
        (Kind.OK, Kind.AKASH_REJECTED, Kind.INVALID_INPUT),
        mcp="inventory",
        data_keys=("models", "providers", "max_free"),
    ),
    Command(
        "quote",
        "show bids for this request, then close; costs nothing",
        "write",
        (*BOX_SPEC, CAP_OPTIONAL),
        (Kind.OK, Kind.NO_OFFER, Kind.AKASH_REJECTED, Kind.CLOSE_UNCONFIRMED, Kind.INVALID_INPUT),
        mcp="quote",
        data_keys=("bids",),
    ),
    Command(
        "up",
        "rent a box and return once its agent answers /health",
        "write",
        (
            NAME,
            *BOX_SPEC,
            CAP_REQUIRED,
            Arg("dry_run", "bool", "--dry-run", default=False, help="print the SDL and stop"),
        ),
        (Kind.OK, *START_FAILURES),
        rents=True,
        mcp="up",
        data_keys=("id", "dseq", "provider", "url", "gpu", "usd_hr", "hours", "run_id"),
    ),
    Command(
        "run",
        "one-shot: rent, run, fetch, close; use exec to attach instead",
        "write",
        (
            Arg("name", flag="--name", default=""),
            Arg("put", flag="--put", many=True, help="LOCAL[:REMOTE]"),
            *WAIT_ARGS,
            Arg("resume", "bool", "--resume", default=False),
            Arg(
                "durable",
                "bool",
                "--durable",
                default=False,
                help="enable multi-epoch checkpoint failover under $BARGE_CKPT",
                experimental=True,
            ),
            Arg(
                "ckpt_dir",
                flag="--ckpt-dir",
                default="",
                help="local checkpoint sync directory",
                experimental=True,
            ),
            Arg(
                "max_epochs",
                "int",
                "--max-epochs",
                default=3,
                help="max failover epochs",
                experimental=True,
            ),
            Arg(
                "webhook",
                flag="--webhook",
                default="",
                help="webhook URL for lifecycle events",
                experimental=True,
            ),
            *BOX_SPEC,
            CAP_REQUIRED,
            Arg("command", rest=True, required=True, help="command after --"),
        ),
        (Kind.OK, *START_FAILURES, *JOB_ENDINGS),
        rents=True,
        data_keys=("job_phase", "job_exit", "receipt"),
    ),
    Command(
        "put",
        "upload a local file to /w on the box",
        "write",
        (NAME, Arg("local", required=True), Arg("remote")),
        (Kind.OK, *ATTACH_FAILURES),
        mcp="put",
        data_keys=("path", "bytes"),
    ),
    Command(
        "get",
        "download a file or folder from /w; all or nothing",
        "write",
        (NAME, Arg("remote", required=True), Arg("local")),
        (Kind.OK, Kind.DOWNLOAD_FAILED, *ATTACH_FAILURES),
        mcp="get",
        data_keys=("path", "bytes", "files"),
    ),
    Command(
        "files",
        "list files under /w on the box",
        "read",
        (NAME, Arg("path", default="")),
        (Kind.OK, *ATTACH_FAILURES),
        mcp="files",
        data_keys=("entries", "total", "truncated"),
    ),
    Command(
        "exec",
        "start a background job on an existing box; never rents",
        "write",
        (
            NAME,
            JOB,
            Arg("command", required=True),
            Arg("resume", "bool", "--resume", default=False),
        ),
        (Kind.OK, *ATTACH_FAILURES),
        mcp="run_job",
        data_keys=("job", "box", "existing"),
    ),
    Command(
        "sh",
        "run a short command, under about 50 s",
        "write",
        (NAME, Arg("command", required=True), Arg("timeout", "float", "--timeout", default=50.0)),
        (Kind.OK, Kind.JOB_FAILED, *ATTACH_FAILURES),
        mcp="sh",
        data_keys=("code", "out", "err"),
    ),
    Command(
        "logs",
        "print or stream a job's log",
        "read",
        (
            NAME,
            JOB,
            Arg("tail", "int", "--tail", default=4000),
            Arg(
                "follow",
                "bool",
                "--follow",
                default=False,
                help="stream new log output until the job ends",
            ),
            Arg(
                "every",
                "float",
                "--every",
                default=2.0,
                help="poll interval in seconds when following",
            ),
        ),
        (Kind.OK, *ATTACH_FAILURES),
        data_keys=("log",),
    ),
    Command(
        "job",
        "a job's state, exit code and log tail",
        "read",
        (NAME, JOB, Arg("tail", "int", "--tail", default=4000)),
        (Kind.OK, *ATTACH_FAILURES),
        mcp="job_status",
        data_keys=("state", "exit", "log"),
    ),
    Command(
        "jobs",
        "jobs on one box, or on every open box",
        "read",
        (Arg("name"),),
        (Kind.OK, Kind.PARTIAL_INVENTORY, Kind.NOT_FOUND, Kind.CORRUPT_STATE),
        mcp="jobs",
        data_keys=("jobs", "unreachable_boxes", "starting_boxes"),
    ),
    Command(
        "kill",
        "stop a job; a no-op once it has ended",
        "write",
        (NAME, JOB),
        (Kind.OK, *ATTACH_FAILURES),
        mcp="kill",
        data_keys=("state", "already"),
    ),
    Command(
        "wait",
        "block until a job ends, then fetch outputs and optionally close",
        "write",
        (NAME, JOB, *WAIT_ARGS, Arg("down", "bool", "--down", default=False)),
        (Kind.OK, *JOB_ENDINGS, *ATTACH_FAILURES),
        mcp="wait_job",
        data_keys=("job_phase", "job_exit", "outputs"),
    ),
    Command(
        "cost",
        "one box, or with no name: today, 7 days and open boxes",
        "read",
        (Arg("name"),),
        (Kind.OK, Kind.PARTIAL_INVENTORY, Kind.NOT_FOUND, Kind.CORRUPT_STATE),
        mcp="cost",
        data_keys=("today_usd", "week_usd"),
    ),
    Command(
        "status",
        "where a box is: phase, chain, agent, spend",
        "read",
        (NAME,),
        (Kind.OK, Kind.NOT_FOUND, Kind.CORRUPT_STATE),
        mcp="status",
        data_keys=("state", "dseq", "url"),
    ),
    Command(
        "receipt",
        "cost of a box over all its attempts, failed ones included",
        "read",
        (NAME,),
        (Kind.OK, Kind.NOT_FOUND, Kind.CORRUPT_STATE),
        mcp="receipt",
        data_keys=("cost_usd", "attempts", "closed_verified"),
    ),
    Command(
        "down",
        "close a box in any phase and wait for Akash to confirm",
        "write",
        (NAME,),
        (Kind.OK, Kind.CLOSE_UNCONFIRMED, Kind.NOT_FOUND, Kind.CORRUPT_STATE),
        mcp="down",
        data_keys=("closed", "cost_usd"),
    ),
    Command(
        "ls",
        "open boxes and every active deployment on the account",
        "read",
        (),
        (Kind.OK, Kind.PARTIAL_INVENTORY, Kind.CORRUPT_STATE),
        mcp="list_active",
        data_keys=("boxes", "ours_open", "untracked_active_dseq"),
    ),
    Command(
        "gc",
        "find orphans and expired boxes; --yes closes them",
        "write",
        (Arg("yes", "bool", "--yes", default=False),),
        (Kind.OK, Kind.CLOSE_UNCONFIRMED, Kind.AKASH_REJECTED, Kind.CORRUPT_STATE),
        mcp="gc",
        data_keys=("closed", "would_close", "foreign"),
    ),
    Command(
        "ledger",
        "every ended lease with its cost",
        "read",
        (Arg("providers", "bool", "--providers", default=False),),
        (Kind.OK, Kind.CORRUPT_STATE),
        mcp="ledger",
        data_keys=("rows",),
    ),
    Command(
        "canary",
        "check every active deployment on the account against local records",
        "read",
        (),
        (Kind.OK, Kind.UNEXPECTED_SPEND, Kind.AKASH_REJECTED, Kind.CORRUPT_STATE),
        mcp="canary",
        data_keys=("active", "ours", "unexpected", "closed_but_active"),
    ),
    Command(
        "login",
        "store an Akash Console API key in the OS keychain",
        "write",
        (),
        (Kind.OK, Kind.AKASH_REJECTED, Kind.INVALID_INPUT),
        interactive=True,
        data_keys=("source", "stored", "valid"),
    ),
    Command(
        "doctor",
        "check version, key, balance, network and state",
        "read",
        (
            Arg(
                "repair",
                "bool",
                "--repair",
                default=False,
                help="rebuild damaged local state without guessing a new identity",
            ),
            Arg(
                "install_id",
                flag="--install-id",
                default="",
                help="installation id to restore with --repair",
            ),
        ),
        (Kind.OK, Kind.AKASH_REJECTED, Kind.PARTIAL_INVENTORY, Kind.CORRUPT_STATE),
        mcp="doctor",
        data_keys=("version", "key_valid", "installation"),
    ),
    Command(
        "skill",
        "install agent instructions",
        "write",
        (
            Arg("action", required=True, help="install"),
            Arg("path", flag="--path", default="."),
            Arg("force", "bool", "--force", default=False),
        ),
        (Kind.OK, Kind.INVALID_INPUT),
        data_keys=("skill", "agents"),
    ),
    Command(
        "demo",
        "about two-minute demo on a trial GPU or a CPU box",
        "write",
        (),
        (Kind.OK, *START_FAILURES, *JOB_ENDINGS),
        rents=True,
        data_keys=("trial_gpu", "output", "receipt"),
    ),
    Command(
        "update",
        "upgrade the runbarge package",
        "write",
        (
            Arg(
                "check",
                "bool",
                "--check",
                default=False,
                help="report current and latest, install nothing",
            ),
        ),
        (Kind.OK, Kind.START_FAILED),
        data_keys=("current", "latest", "update_available"),
    ),
    Command(
        "uninstall",
        "remove the keychain entry and, with --purge, local state",
        "write",
        (
            Arg("yes", "bool", "--yes", default=False),
            Arg("purge", "bool", "--purge", default=False),
        ),
        (Kind.OK, Kind.INVALID_INPUT),
        data_keys=("keyring_removed", "state_removed"),
    ),
    Command(
        "watch",
        "headless watcher loop with optional webhook notifications",
        "write",
        (
            NAME,
            JOB,
            Arg("every", "float", "--every", default=30.0),
            Arg("unreachable_min", "float", "--unreachable-min", default=20.0),
            Arg(
                "webhook",
                flag="--webhook",
                default="",
                help="webhook URL for lifecycle events",
                experimental=True,
            ),
            Arg("webhook_secret", flag="--webhook-secret", default="", experimental=True),
            Arg("down", "bool", "--down", default=False),
        ),
        (Kind.OK, *JOB_ENDINGS, *ATTACH_FAILURES),
        data_keys=("job_phase", "job_exit"),
        experimental=True,
    ),
    Command(
        "init",
        "write default ~/.config/barge/config.toml with spend safety defaults",
        "write",
        (
            Arg("budget_per_day", "float", "--budget-per-day", default=10.0),
            Arg("require_pilot", "bool", "--require-pilot", default=False),
            Arg("deny", flag="--deny", default=""),
            Arg("force", "bool", "--force", default=False),
            Arg("config_path", flag="--config-path", default=""),
        ),
        (Kind.OK, Kind.INVALID_INPUT),
        data_keys=("path", "budget_usd_per_day", "require_pilot"),
    ),
    Command("mcp", "run the MCP server on stdio", "write", (), (Kind.OK,), interactive=True),
)

COMMAND_REGISTRY: Mapping[str, Command] = {c.verb: c for c in _COMMANDS}

NOTICE_EXEMPT = frozenset({"update", "doctor", "mcp"})

GLOBAL_FLAGS = ("--json", "--version", "--help", "--experimental")


def verbs() -> frozenset[str]:
    return frozenset(COMMAND_REGISTRY)


def mcp_tools(*, include_experimental: bool = False) -> list[dict[str, Any]]:
    return [
        {
            "name": c.mcp,
            "description": c.help,
            "inputSchema": c.input_schema(include_experimental=include_experimental),
            "verb": c.verb,
        }
        for c in _COMMANDS
        if c.mcp and (include_experimental or not c.experimental)
    ]


@dataclass(frozen=True)
class Parsed:
    verb: str
    values: Mapping[str, Any] = field(default_factory=dict)
    json: bool = False
