from __future__ import annotations

import json
import os
import secrets
import shlex
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from ...akash import registry
from ...akash.console import NotFoundOnConsole
from ...akash.ops import DefinitiveError, TransientError, retry
from ...kernel import images
from ...kernel.accounting import AttemptCost, Rates, RunCost, attempt_spend, worst_case_spend
from ...kernel.budget import ExecutionBudget
from ...kernel.checkpoint import CheckpointManifest, can_accept_manifest, validate_rel_path
from ...kernel.decisions import provider_history
from ...kernel.failover import FailureClass, classify_failure, decide_failover, fenced_epoch_valid
from ...kernel.ids import (
    BoxName,
    Dseq,
    JobName,
    RelRemotePath,
    RunId,
    box_name,
    commit_sha,
    job_name,
    rel_remote_path,
    run_id,
    run_token,
)
from ...kernel.outcome import (
    AkashRejected,
    BootFailed,
    BoxUnreachable,
    BudgetExceeded,
    Cancelled,
    CloseUnconfirmed,
    DeadlineExceeded,
    DownloadFailed,
    Failure,
    InvalidInput,
    JobFailed,
    JobLost,
    NoOffer,
    Outcome,
    SetupFailed,
    StartFailed,
    ok,
)
from ...kernel.records import AttemptRecord, RunRecord
from ...kernel.settings import EXPERIMENTAL_ENV, experimental_enabled
from ...kernel.spec import BoxSpec
from ...kernel.state import (
    JOB_TERMINAL,
    BoxEvent,
    BoxPhase,
    JobPhase,
    job_event_from_report,
    job_transition,
)
from ...remote.client import AgentError, BoxClient, ProviderUnreachable
from ...remote.staging import contained, local_target, sha256_file, staged_dir
from ...store.db import NameTaken
from ...store.liveness import RunLease, hold, owner_running, this_owner
from ..attach import Attached
from ..env import WriteEnv
from .jobs import _check_boot, _set_phase, submit
from .lifecycle import close_verified, finish_run, reconcile
from .transfer import get_one
from .up import Retryable, Starter, _attempt, _deny, _resolve_models

EventHook = Callable[[str, dict[str, Any]], None]


@dataclass(frozen=True)
class DurableResult:
    box: BoxName
    run_id: RunId
    epochs: int
    failovers: int
    checkpoints_synced: int
    total_cost_usd: float
    receipt: dict[str, Any]
    outputs: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "box": self.box,
            "run_id": self.run_id,
            "epochs": self.epochs,
            "failovers": self.failovers,
            "checkpoints_synced": self.checkpoints_synced,
            "total_cost_usd": round(self.total_cost_usd, 6),
            "outputs": list(self.outputs),
            "receipt": self.receipt,
        }


def _parse_manifest_entries(raw_files: Any) -> dict[str, tuple[int | None, str]]:
    """Parse manifest files as a path to (declared size or None, sha256) map."""
    out: dict[str, tuple[int | None, str]] = {}
    if raw_files is None:
        return out
    if isinstance(raw_files, dict):
        items: list[tuple[Any, Any, Any]] = [
            (raw_path, None, raw_sha) for raw_path, raw_sha in raw_files.items()
        ]
    elif isinstance(raw_files, list):
        items = []
        for entry in raw_files:
            if not isinstance(entry, dict):
                raise InvalidInput("checkpoint manifest file entry must be an object")
            path = entry.get("rel_path") if entry.get("rel_path") is not None else entry.get("path")
            digest = entry.get("sha256") if entry.get("sha256") is not None else entry.get("sha")
            size = entry.get("size")
            if size is not None and (
                isinstance(size, bool) or not isinstance(size, int) or size < 0
            ):
                raise InvalidInput("checkpoint manifest file size must be a non-negative integer")
            if not isinstance(path, str) or not isinstance(digest, str):
                raise InvalidInput(
                    "checkpoint manifest file entry requires rel_path/path and sha256"
                )
            items.append((path, size, digest))
    else:
        raise InvalidInput("checkpoint manifest 'files' must be an object or list")
    for raw_path, size, raw_sha in items:
        if not isinstance(raw_path, str) or not isinstance(raw_sha, str):
            raise InvalidInput("checkpoint manifest file path and sha256 must be strings")
        rel = rel_remote_path(raw_path)
        validate_rel_path(rel)
        sha = commit_sha(raw_sha.strip().lower())
        out[rel] = (size, sha)
    return out


@dataclass
class CheckpointTracker:
    ckpt_local_dir: Path
    remote_ckpt_dir: RelRemotePath
    active_epoch: int = 0
    latest_epoch: int | None = None
    latest_step: int | None = None
    latest_dir: Path | None = None
    latest_run_id: str | None = None
    synced_count: int = 0

    def fence(self, next_epoch: int) -> None:
        self.active_epoch = next_epoch

    def sync_from_client(
        self,
        client: BoxClient,
        writer_epoch: int,
        budget: ExecutionBudget,
        on_event: EventHook | None = None,
        expected_run_id: RunId | None = None,
    ) -> Path | None:
        if not fenced_epoch_valid(self.active_epoch, writer_epoch):
            return None
        manifest_remote = rel_remote_path(f"{self.remote_ckpt_dir}/manifest.json")
        stat = client.stat(manifest_remote, budget)
        if stat is None or stat.get("isdir"):
            return None
        self.ckpt_local_dir.mkdir(parents=True, exist_ok=True)
        tmp_manifest = self.ckpt_local_dir / f".manifest.{secrets.token_hex(6)}.json"
        target_manifest = local_target(str(tmp_manifest))
        try:
            client.get_file(manifest_remote, int(stat["size"]), target_manifest, budget)
            raw = json.loads(tmp_manifest.read_text())
        finally:
            if tmp_manifest.exists():
                tmp_manifest.unlink()
        if not isinstance(raw, dict):
            return None
        step = raw.get("step")
        if not isinstance(step, int) or isinstance(step, bool) or step < 0:
            return None
        raw_epoch = raw.get("epoch")
        if not isinstance(raw_epoch, int) or isinstance(raw_epoch, bool) or raw_epoch < 0:
            return None
        manifest_epoch = raw_epoch
        if not fenced_epoch_valid(self.active_epoch, manifest_epoch):
            return None
        if manifest_epoch != writer_epoch:
            return None
        raw_run = raw.get("run_id")
        if raw_run is not None:
            if not isinstance(raw_run, str) or not raw_run:
                return None
            if expected_run_id is not None and raw_run != expected_run_id:
                return None
        manifest_run_id = raw_run if isinstance(raw_run, str) else (expected_run_id or "checkpoint")
        entries = _parse_manifest_entries(raw.get("files"))
        candidate = CheckpointManifest(
            run_id=manifest_run_id,
            epoch=manifest_epoch,
            step=step,
            created_at=0.0,
            files=(),
        )
        current_epoch = self.latest_epoch if self.latest_epoch is not None else -1
        current_step = self.latest_step if self.latest_step is not None else 0
        if not can_accept_manifest(current_epoch, current_step, candidate):
            return None
        step_dir = self.ckpt_local_dir / f"epoch_{manifest_epoch}" / f"step_{step}"
        with staged_dir(step_dir, secrets.token_hex(6)) as stage:
            files_out: list[dict[str, Any]] = []
            for rel_file, (declared_size, expected_sha) in sorted(entries.items()):
                target = contained(stage, rel_file)
                remote_file = rel_remote_path(f"{self.remote_ckpt_dir}/{rel_file}")
                fstat = client.stat(remote_file, budget)
                if fstat is None or fstat.get("isdir"):
                    raise DownloadFailed(f"checkpoint file {rel_file} is missing on box")
                size = int(fstat["size"])
                if declared_size is not None and declared_size != size:
                    raise DownloadFailed(
                        f"checkpoint file {rel_file} size differs from the manifest"
                    )
                client.get_file(remote_file, size, target, budget)
                if sha256_file(target.path) != expected_sha:
                    raise DownloadFailed(f"checkpoint file {rel_file} failed sha256 check")
                files_out.append({"rel_path": rel_file, "size": size, "sha256": expected_sha})
            manifest_out = {
                "run_id": manifest_run_id,
                "step": step,
                "epoch": manifest_epoch,
                "created_at": raw.get("created_at", 0.0),
                "files": files_out,
            }
            (stage / "manifest.json").write_text(json.dumps(manifest_out, sort_keys=True))
        if not fenced_epoch_valid(self.active_epoch, manifest_epoch):
            return None
        self.latest_epoch = manifest_epoch
        self.latest_step = step
        self.latest_dir = step_dir
        self.latest_run_id = manifest_run_id
        self.synced_count += 1
        if on_event is not None:
            on_event(
                "checkpoint",
                {
                    "epoch": manifest_epoch,
                    "step": step,
                    "path": str(step_dir),
                    "files": sorted(entries),
                },
            )
        return step_dir

    def restore(self, client: BoxClient, budget: ExecutionBudget) -> bool:
        if self.latest_dir is None:
            return False
        manifest_path = self.latest_dir / "manifest.json"
        if not manifest_path.is_file():
            return False
        raw = json.loads(manifest_path.read_text())
        entries = _parse_manifest_entries(raw.get("files"))
        for rel_file in sorted(entries):
            declared_size, expected_sha = entries[rel_file]
            local_file = contained(self.latest_dir, rel_file).path
            if not local_file.is_file():
                raise DownloadFailed(f"checkpoint file {rel_file} is missing locally")
            if declared_size is not None and local_file.stat().st_size != declared_size:
                raise DownloadFailed(f"checkpoint file {rel_file} size changed since it was synced")
            if sha256_file(local_file) != expected_sha:
                raise DownloadFailed(f"checkpoint file {rel_file} failed sha256 check")
            remote_file = rel_remote_path(f"{self.remote_ckpt_dir}/{rel_file}")
            client.put(local_file, remote_file, budget)
        manifest_remote = rel_remote_path(f"{self.remote_ckpt_dir}/manifest.json")
        client.put(manifest_path, manifest_remote, budget)
        return True


def _emit(on_event: EventHook | None, kind: str, payload: dict[str, Any]) -> None:
    if on_event is not None:
        on_event(kind, payload)


def _epoch_cmd(epoch: int, rel_ckpt: RelRemotePath, cmd: str) -> str:
    quoted_rel = shlex.quote(rel_ckpt)
    prefix = (
        f"export BARGE_EPOCH={epoch}; "
        f'if [ "$PWD" = "/w" ]; then export BARGE_CKPT=/w/{quoted_rel}; '
        f'else export BARGE_CKPT="$PWD"/{quoted_rel}; fi'
    )
    return f"{prefix}\n{cmd}"


def _child_box_name(base: BoxName, epoch: int, discriminator: str = "") -> BoxName:
    suffix = f"-e{epoch}{discriminator}"
    trimmed = base[: 63 - len(suffix)].rstrip(".-_")
    if not trimmed:
        trimmed = "box"
    return box_name(f"{trimmed}{suffix}")


def _name_is_live(env: WriteEnv, name: BoxName) -> bool:
    reader = env.reader()
    try:
        return reader.live_box(name) is not None
    finally:
        reader.close()


def _claim_run(
    env: WriteEnv,
    name: BoxName,
    spec: BoxSpec,
    created: float,
    deadline: float,
    note: str,
) -> tuple[RunRecord, RunLease]:
    """Hold the liveness lock before inserting the run, so no other process can race it."""
    rid = run_id(env.installation, run_token(secrets.token_hex(8)))
    lease = hold(env.root, rid)
    if lease is None:
        raise StartFailed(
            f"could not take the liveness lock for {rid}",
            ["barge ls", "barge gc --yes"],
        )
    record = RunRecord(
        run=rid,
        name=name,
        kind="box",
        spec=spec,
        created=created,
        deadline=deadline,
        owner=this_owner(),
        note=note,
    )
    try:
        with env.writer().write_tx() as tx:
            tx.create_run(record)
    except BaseException:
        lease.release()
        raise
    return record, lease


def _read_run(env: WriteEnv, rid: RunId) -> RunRecord:
    reader = env.reader()
    try:
        found = reader.run(rid)
    finally:
        reader.close()
    assert found is not None
    return found


def _load_runs(env: WriteEnv, run_ids: Sequence[RunId]) -> list[RunRecord]:
    reader = env.reader()
    try:
        out: list[RunRecord] = []
        for rid in run_ids:
            found = reader.run(rid)
            if found is not None:
                out.append(found)
        return out
    finally:
        reader.close()


def _full_run_cost(env: WriteEnv, run_ids: Sequence[RunId], spec: BoxSpec) -> RunCost:
    records = _load_runs(env, run_ids)
    attempts: list[AttemptCost] = []
    for rec in records:
        for att in rec.attempts:
            attempts.append(att.cost())
    return RunCost(attempts=tuple(attempts), budget_usd=spec.budget_usd, max_usd_hr=spec.max_usd_hr)


def _combined_receipt(
    records: Sequence[RunRecord],
    rates: Rates,
    now: float,
    funding: str,
    outputs: list[str],
    epochs: int,
    failovers: int,
) -> dict[str, Any]:
    primary = records[0]
    latest = records[-1]
    cur = latest.current
    attempts_list: list[dict[str, Any]] = []
    all_attempts: list[AttemptRecord] = []
    for rec in records:
        all_attempts.extend(rec.attempts)
    for idx, att in enumerate(all_attempts):
        attempts_list.append(
            {
                "epoch": idx,
                "run_id": att.run,
                "dseq": att.dseq,
                "provider": att.provider,
                "phase": att.phase.value,
                "usd_hr": round(rates.usd_hr(att.uact), 6),
                "uact_per_block": att.uact,
                "cost_usd": round(attempt_spend(att.cost(), rates, now), 6),
                "cause": att.cause,
                "reason": att.reason,
            }
        )
    total_cost = sum(worst_case_spend(rec.cost(), rates, now) for rec in records)
    closed_times = [a.closed_at for a in all_attempts if a.closed_at is not None]
    end = max(closed_times) if closed_times else now
    return {
        "box": primary.name,
        "run_id": primary.run,
        "gpu": cur.gpu if cur is not None and cur.gpu else primary.spec.gpu_label,
        "provider": cur.provider if cur is not None else "",
        "usd_hr": round(rates.usd_hr(cur.uact), 6) if cur is not None else 0.0,
        "wall_s": round(end - primary.created, 1),
        "cost_usd": round(total_cost, 6),
        "attempts": attempts_list,
        "closed_verified": all(
            a.phase in (BoxPhase.CLOSED, BoxPhase.ABANDONED) for a in all_attempts
        ),
        "block_seconds": rates.block.seconds,
        "block_source": rates.block.source,
        "funding": funding,
        "outputs": outputs,
        "epochs": epochs,
        "failovers": failovers,
    }


def _funding(env: WriteEnv, budget: ExecutionBudget) -> str:
    try:
        return retry(env.console().funding(), budget.within(15))
    except (DeadlineExceeded, DefinitiveError):
        return "unknown"


def _check_chain_dead(env: WriteEnv, dseq: Dseq | None, budget: ExecutionBudget) -> str | None:
    if dseq is None:
        return None
    try:
        view = retry(env.console().deployment(dseq), budget.within(15))
    except NotFoundOnConsole:
        return "deployment missing on Akash"
    except (DefinitiveError, DeadlineExceeded):
        return None
    if view.closed:
        return "deployment closed on Akash"
    if view.lease_closed:
        return "lease closed on Akash"
    return None


def _try_sync_checkpoint(
    tracker: CheckpointTracker,
    client: BoxClient,
    writer_epoch: int,
    budget: ExecutionBudget,
    on_event: EventHook | None,
    expected_run_id: RunId,
) -> None:
    try:
        tracker.sync_from_client(
            client, writer_epoch, budget, on_event, expected_run_id=expected_run_id
        )
    except (AgentError, DownloadFailed, InvalidInput, ValueError, json.JSONDecodeError):
        return


def _stop_requested(env: WriteEnv, record: RunRecord, root_run_id: RunId) -> bool:
    if record.cancel is not None:
        return True
    if record.run == root_run_id:
        return False
    return _read_run(env, root_run_id).cancel is not None


def _abort_open_attempt(env: WriteEnv, active_run: RunRecord, budget: ExecutionBudget) -> None:
    """Best-effort close of the open attempt so an unexpected abort never leaves a live box."""
    try:
        fresh = _close_active_attempt_if_open(env, active_run, budget, BoxEvent.CLOSE_REQUESTED)
        if fresh.all_terminal:
            finish_run(env, fresh.run, "durable run aborted unexpectedly")
    except BaseException:
        return


def _close_active_attempt_if_open(
    env: WriteEnv,
    active_run: RunRecord,
    budget: ExecutionBudget,
    reason: BoxEvent,
) -> RunRecord:
    fresh = _read_run(env, active_run.run)
    cur = fresh.current
    if cur is not None and not cur.terminal:
        close_verified(env, fresh.run, cur.epoch, budget, reason)
        fresh = _read_run(env, fresh.run)
    return fresh


def _create_initial_run(
    env: WriteEnv,
    name: BoxName,
    spec: BoxSpec,
    t0: float,
    deadline: float,
    budget: ExecutionBudget,
) -> tuple[RunRecord, RunLease]:
    for _ in range(4):
        if _name_is_live(env, name):
            reader = env.reader()
            try:
                existing = reader.live_box(name)
            finally:
                reader.close()
            if existing is not None and owner_running(env.root, existing.run):
                raise InvalidInput(f"box {name} is already starting or running in another process")
            result = reconcile(env, budget.within(300), apply_changes=True)
            if name not in result.freed:
                raise CloseUnconfirmed(
                    f"{name} has an open deployment that is not confirmed closed",
                    [f"barge down {name}", "barge gc --yes"],
                )
            continue
        try:
            return _claim_run(env, name, spec, t0, deadline, "")
        except NameTaken:
            continue
    raise StartFailed(f"could not claim the name {name}; another process keeps taking it")


def _create_child_run(
    env: WriteEnv,
    base: BoxName,
    epoch: int,
    spec: BoxSpec,
    created: float,
    deadline: float,
    note: str,
) -> tuple[RunRecord, RunLease]:
    for attempt in range(8):
        discriminator = "" if attempt == 0 else f"-{secrets.token_hex(2)}"
        candidate = _child_box_name(base, epoch, discriminator)
        if _name_is_live(env, candidate):
            continue
        try:
            return _claim_run(env, candidate, spec, created, deadline, note)
        except NameTaken:
            continue
    raise StartFailed(
        f"could not claim a failover name for {base} epoch {epoch}",
        [f"barge down {base}", "barge gc --yes"],
    )


def _provision_epoch(
    env: WriteEnv,
    active_run: RunRecord,
    epoch_spec: BoxSpec,
    deny: set[str],
    timeout_min: float,
    rates: Rates,
    budget: ExecutionBudget,
    t0: float,
    root_run_id: RunId,
) -> AttemptRecord:
    starter = Starter(env, active_run, rates, budget, t0, root_run_id=root_run_id)
    reader = env.reader()
    try:
        history = provider_history(reader.ledger(), epoch_spec.image, env.clock.now())
    finally:
        reader.close()
    last = ""
    for _ in range(epoch_spec.retries + 1):
        try:
            return _attempt(starter, epoch_spec, deny, None, timeout_min, dict(history))
        except Retryable as exc:
            last = str(exc)
            failed = starter.fresh().current
            if failed is not None and failed.provider:
                deny.add(failed.provider)
            starter.say(f"attempt failed and closed: {last}")
            continue
    raise StartFailed(
        f"gave up provisioning after {epoch_spec.retries + 1} attempts: {last}",
        ["barge quote", "retry with a larger --start-timeout"],
    )


def _watch_and_sync(
    env: WriteEnv,
    attached: Attached,
    job: JobName,
    tracker: CheckpointTracker,
    writer_epoch: int,
    run_ids: Sequence[RunId],
    root_run_id: RunId,
    logical_spec: BoxSpec,
    logical_deadline: float,
    rates: Rates,
    sync_every_s: float,
    unreachable_min: float,
    budget: ExecutionBudget,
    on_event: EventHook | None,
) -> tuple[JobPhase, int | None, str]:
    phase = JobPhase.SUBMITTED
    unreachable_since: float | None = None
    poll_timeout = min(30.0, max(10.0, unreachable_min * 30.0))
    while True:
        record = _read_run(env, attached.record.run)
        now = env.clock.now()
        if _stop_requested(env, record, root_run_id):
            close_verified(env, record.run, attached.attempt.epoch, budget, BoxEvent.CANCEL)
            raise Cancelled("stopped by a stop request")
        if now >= logical_deadline or now >= record.deadline:
            close_verified(
                env, record.run, attached.attempt.epoch, budget, BoxEvent.DEADLINE_REACHED
            )
            raise DeadlineExceeded(f"the {logical_spec.hours:g}h limit ran out")
        current = record.current
        runtime_deadline = (
            current.runtime_deadline if current is not None else attached.attempt.runtime_deadline
        )
        if now >= runtime_deadline:
            close_verified(
                env, record.run, attached.attempt.epoch, budget, BoxEvent.DEADLINE_REACHED
            )
            raise DeadlineExceeded(
                "the attempt runtime limit ran out; spend is frozen at the runtime deadline"
            )
        full_cost = _full_run_cost(env, run_ids, logical_spec)
        if budget_exhausted_for(full_cost, rates, now + sync_every_s):
            _emit(
                on_event,
                "budget_halted",
                {"epoch": writer_epoch, "budget_usd": logical_spec.budget_usd},
            )
            res = close_verified(
                env, record.run, attached.attempt.epoch, budget, BoxEvent.BUDGET_EXHAUSTED
            )
            if res.verified:
                finish_run(env, record.run, "closed at the --budget cap")
            cap = (
                f"${logical_spec.budget_usd:.2f}" if logical_spec.budget_usd is not None else "cap"
            )
            raise BudgetExceeded(
                f"--budget {cap} reached; the box is "
                f"{'closed' if res.verified else 'closing, not yet confirmed'}",
                [f"barge receipt {record.name}"],
            )
        if record.ended is not None or record.ready is None:
            raise JobLost("the box closed")
        before_poll = env.clock.now()
        try:
            _check_boot(env, attached, budget)
            _try_sync_checkpoint(
                tracker,
                attached.client,
                writer_epoch,
                budget.within(poll_timeout),
                on_event,
                attached.record.run,
            )
            info = attached.client.job(job, budget.within(poll_timeout), tail=2000)
            unreachable_since = None
        except (ProviderUnreachable, TransientError, DeadlineExceeded) as exc:
            chain_reason = _check_chain_dead(env, attached.attempt.dseq, budget)
            if chain_reason is not None:
                raise JobLost(chain_reason) from None
            unreachable_since = unreachable_since or before_poll
            if env.clock.now() - unreachable_since > unreachable_min * 60.0:
                raise BoxUnreachable(
                    f"box {record.name} stopped answering for {unreachable_min:g} min ({exc}); "
                    "it may still be billing",
                    [f"barge status {record.name}", f"barge down {record.name}"],
                ) from None
            budget.sleep(sync_every_s)
            continue
        if info is None:
            raise JobLost("the agent has no record of the job")
        event = job_event_from_report(str(info.get("state")), info.get("exit"))
        phase = job_transition(phase, event)
        if phase in JOB_TERMINAL:
            _set_phase(env, record, job, phase, info.get("exit"))
            if phase is JobPhase.SUCCEEDED:
                try:
                    _try_sync_checkpoint(
                        tracker,
                        attached.client,
                        writer_epoch,
                        budget.within(poll_timeout),
                        on_event,
                        attached.record.run,
                    )
                except (ProviderUnreachable, TransientError, DeadlineExceeded):
                    pass
            return phase, info.get("exit"), str(info.get("log") or "")
        budget.sleep(sync_every_s)


def budget_exhausted_for(run: RunCost, rates: Rates, horizon: float) -> bool:
    if run.budget_usd is None:
        return False
    return worst_case_spend(run, rates, horizon) >= run.budget_usd - 1e-9


def run_durable(
    env: WriteEnv,
    name: BoxName,
    spec: BoxSpec,
    cmd: str,
    *,
    puts: Sequence[str] = (),
    gets: Sequence[str] = (),
    ckpt_local_dir: Path,
    remote_ckpt_dir: str = ".barge-ckpt",
    max_epochs: int = 3,
    sync_every_s: float = 2.0,
    unreachable_min: float = 0.5,
    budget: ExecutionBudget,
    on_event: EventHook | None = None,
    experimental: bool | None = None,
) -> Outcome:
    """Run a job with automatic checkpoint sync, epoch fencing, and provider-death failover."""
    enabled = experimental if experimental is not None else experimental_enabled(os.environ)
    if not enabled:
        raise InvalidInput(
            "durable failover and $BARGE_CKPT sync are experimental; "
            f"pass --experimental or set {EXPERIMENTAL_ENV}=1"
        )
    if max_epochs < 1:
        raise InvalidInput("max_epochs must be 1 or more")
    if sync_every_s <= 0:
        raise InvalidInput("sync_every_s must be above 0")
    if unreachable_min <= 0:
        raise InvalidInput("unreachable_min must be above 0")
    rel_ckpt = rel_remote_path(remote_ckpt_dir)
    ckpt_local_dir.mkdir(parents=True, exist_ok=True)
    tracker = CheckpointTracker(ckpt_local_dir=ckpt_local_dir, remote_ckpt_dir=rel_ckpt)

    t0 = env.clock.now()
    logical_deadline = t0 + spec.hours * 3600.0
    rates = env.rates()
    resolved_spec = _resolve_models(env, spec, budget)
    timeout_min = env.settings.start_timeout(resolved_spec.gpus)
    info = registry.inspect(env.transport, resolved_spec.image)
    if info is not None:
        if not env.settings.start_timeout_set:
            timeout_min = images.start_timeout_min(timeout_min, info.size_bytes)
        env.say(images.preflight_note(info, resolved_spec.max_usd_hr, timeout_min))

    deny = _deny(env, resolved_spec)
    active_run, initial_lease = _create_initial_run(
        env, name, resolved_spec, t0, logical_deadline, budget
    )
    lease: RunLease | None = initial_lease
    run_ids: list[RunId] = [active_run.run]
    root_run_id = active_run.run

    logical_epoch = 0
    try:
        while True:
            tracker.fence(logical_epoch)
            current_record = _read_run(env, active_run.run)
            if _stop_requested(env, current_record, root_run_id):
                raise Cancelled("stopped by a stop request")
            epoch_spec = replace(active_run.spec, deny_providers=tuple(sorted(deny)))

            failure_exc: Failure | None = None
            is_boot_or_setup = False
            dead_provider = ""
            succeeded = False
            ready_attempt: AttemptRecord | None = None
            job_exit: int | None = None
            job_log = ""
            try:
                ready_attempt = _provision_epoch(
                    env, active_run, epoch_spec, deny, timeout_min, rates, budget, t0, root_run_id
                )
                dead_provider = ready_attempt.provider
                active_run = _read_run(env, active_run.run)
                client = env.box(ready_attempt.url, ready_attempt.token)
                attached = Attached(active_run, ready_attempt, client)

                for pair in puts:
                    local, _, remote = pair.partition(":")
                    source = Path(local).expanduser()
                    target = rel_remote_path(remote or source.name)
                    client.put(source, target, budget)

                tracker.restore(client, budget)

                job_n = job_name(f"durable-e{logical_epoch}")
                epoch_cmd = _epoch_cmd(logical_epoch, rel_ckpt, cmd)
                submit(env, attached, job_n, epoch_cmd, False, budget)

                phase, job_exit, job_log = _watch_and_sync(
                    env,
                    attached,
                    job_n,
                    tracker,
                    logical_epoch,
                    run_ids,
                    root_run_id,
                    resolved_spec,
                    logical_deadline,
                    rates,
                    sync_every_s,
                    unreachable_min,
                    budget,
                    on_event,
                )
                if job_log:
                    env.say(job_log.rstrip())
                if phase is JobPhase.SUCCEEDED:
                    succeeded = True
                elif phase is JobPhase.FAILED:
                    failure_exc = JobFailed(
                        f"job {job_n} failed with exit {job_exit}", data={"job_exit": job_exit}
                    )
                elif phase is JobPhase.KILLED:
                    failure_exc = JobFailed(f"job {job_n} was killed", data={"job_exit": job_exit})
                else:
                    failure_exc = JobLost(f"job {job_n} lost on epoch {logical_epoch}")
            except (BootFailed, SetupFailed) as exc:
                failure_exc = exc
                is_boot_or_setup = True
            except (BudgetExceeded, Cancelled, DeadlineExceeded, NoOffer, AkashRejected) as exc:
                failure_exc = exc
            except (JobLost, BoxUnreachable, StartFailed, CloseUnconfirmed) as exc:
                failure_exc = exc
            except (ProviderUnreachable, TransientError) as exc:
                failure_exc = BoxUnreachable(
                    f"box {name} became unreachable on epoch {logical_epoch}: {exc}",
                    [f"barge status {name}", f"barge down {name}"],
                )
            except Failure as exc:
                failure_exc = exc

            if succeeded:
                break

            assert failure_exc is not None
            fresh_run = _read_run(env, active_run.run)
            if fresh_run.current is not None and fresh_run.current.provider:
                dead_provider = fresh_run.current.provider
            if not isinstance(failure_exc, (BudgetExceeded, Cancelled, CloseUnconfirmed)):
                fresh_run = _close_active_attempt_if_open(
                    env, fresh_run, budget, BoxEvent.CLOSE_REQUESTED
                )
            if fresh_run.current is not None and fresh_run.current.phase is BoxPhase.CREATE_UNKNOWN:
                raise StartFailed(
                    f"{fresh_run.name} has a deployment from epoch {logical_epoch} whose "
                    "creation was never confirmed; barge will not fail over because that "
                    "deployment may still exist",
                    [
                        f"barge status {fresh_run.name}",
                        "barge ls",
                        "barge gc --yes",
                    ],
                )

            job_exit_val = failure_exc.data.get("job_exit")
            failure_class = classify_failure(
                failure_exc.kind,
                job_exit=job_exit_val if isinstance(job_exit_val, int) else None,
                is_boot_or_setup=is_boot_or_setup,
            )
            if isinstance(
                failure_exc,
                (DeadlineExceeded, NoOffer, AkashRejected, InvalidInput, DownloadFailed),
            ):
                failure_class = FailureClass.CANCELLED

            now = env.clock.now()
            full_cost = _full_run_cost(env, run_ids, resolved_spec)
            decision = decide_failover(
                full_cost,
                rates,
                now,
                logical_deadline,
                failure_class,
                logical_epoch,
                max_epochs,
            )

            if not decision.should_failover:
                if fresh_run.all_terminal:
                    finish_run(env, fresh_run.run, f"durable failed: {failure_exc.message}")
                if (
                    failure_class is FailureClass.PROVIDER_DEATH
                    and decision.remaining_budget_usd is not None
                    and decision.runtime_hours * 3600.0 < 120.0
                    and (logical_deadline - now) >= 120.0
                ):
                    _emit(
                        on_event,
                        "budget_halted",
                        {
                            "epoch": logical_epoch,
                            "remaining_budget_usd": decision.remaining_budget_usd,
                            "reason": decision.reason,
                        },
                    )
                    cap = (
                        f"${resolved_spec.budget_usd:.2f}"
                        if resolved_spec.budget_usd is not None
                        else "cap"
                    )
                    raise BudgetExceeded(
                        f"--budget {cap} leaves insufficient budget "
                        f"for failover after epoch {logical_epoch} "
                        f"(${decision.remaining_budget_usd:.4f} remaining)",
                        [f"barge receipt {name}"],
                    ) from None
                if isinstance(failure_exc, BudgetExceeded):
                    _emit(
                        on_event,
                        "budget_halted",
                        {
                            "epoch": logical_epoch,
                            "remaining_budget_usd": decision.remaining_budget_usd,
                            "reason": failure_exc.message,
                        },
                    )
                raise failure_exc

            assert decision.next_epoch is not None
            next_epoch = decision.next_epoch
            if dead_provider:
                deny.add(dead_provider)
            _emit(
                on_event,
                "failover",
                {
                    "from_epoch": logical_epoch,
                    "to_epoch": next_epoch,
                    "denied_provider": dead_provider,
                    "remaining_budget_usd": decision.remaining_budget_usd,
                    "reason": failure_exc.message,
                },
            )
            if fresh_run.all_terminal:
                active_run = fresh_run
            else:
                assert lease is not None
                lease.release()
                lease = None
                child_spec = replace(
                    resolved_spec,
                    budget_usd=decision.remaining_budget_usd,
                    deny_providers=tuple(sorted(deny)),
                )
                child_run, lease = _create_child_run(
                    env,
                    name,
                    next_epoch,
                    child_spec,
                    now,
                    logical_deadline,
                    f"failover epoch {next_epoch} from {active_run.run}",
                )
                run_ids.append(child_run.run)
                active_run = child_run
            logical_epoch = next_epoch

        assert ready_attempt is not None
        outputs: list[str] = []
        download_errors: list[str] = []
        for pair in gets:
            remote, _, local = pair.partition(":")
            try:
                got = get_one(env, attached, remote, local or None, budget)
                outputs.append(got["path"])
                env.say(f"got {got['path']} {got['bytes']} bytes, checksum ok")
            except Failure as exc:
                download_errors.append(f"{remote}: {exc.message}")
        close_res = close_verified(
            env, active_run.run, ready_attempt.epoch, budget, BoxEvent.CLOSE_REQUESTED
        )
        if close_res.verified:
            finish_run(env, active_run.run, "durable run completed")
        now_end = env.clock.now()
        records = _load_runs(env, run_ids)
        epochs = logical_epoch + 1
        failovers = logical_epoch
        rec_data = _combined_receipt(
            records,
            rates,
            now_end,
            _funding(env, budget),
            outputs,
            epochs,
            failovers,
        )
        total_cost = sum(worst_case_spend(r.cost(), rates, now_end) for r in records)
        durable_res = DurableResult(
            box=name,
            run_id=run_ids[0],
            epochs=epochs,
            failovers=failovers,
            checkpoints_synced=tracker.synced_count,
            total_cost_usd=total_cost,
            receipt=rec_data,
            outputs=tuple(outputs),
        )
        result_data = durable_res.to_dict()
        if download_errors:
            result_data["download_errors"] = download_errors
        if not close_res.verified:
            raise CloseUnconfirmed(
                close_res.detail,
                [f"barge down {active_run.name}", "barge ls", "barge gc --yes"],
                result_data,
            )
        if download_errors:
            raise DownloadFailed("; ".join(download_errors), [f"barge files {name}"], result_data)
        _emit(
            on_event,
            "completed",
            {
                "epoch": logical_epoch,
                "epochs": epochs,
                "failovers": failovers,
                "checkpoints_synced": tracker.synced_count,
                "total_cost_usd": round(total_cost, 6),
            },
        )
        return ok(result_data, f"durable job succeeded across {epochs} epoch(s)")
    except AgentError:
        _abort_open_attempt(env, active_run, budget)
        raise
    except BaseException:
        _abort_open_attempt(env, active_run, budget)
        raise
    finally:
        if lease is not None:
            lease.release()
