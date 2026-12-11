from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ...akash.ops import TransientError
from ...kernel.accounting import budget_exhausted
from ...kernel.budget import ExecutionBudget
from ...kernel.ids import BoxName, JobName, rel_remote_path
from ...kernel.outcome import (
    BoxUnreachable,
    BudgetExceeded,
    CloseUnconfirmed,
    DeadlineExceeded,
    DownloadFailed,
    Failure,
    InvalidInput,
    JobFailed,
    JobLost,
    NotFound,
    Outcome,
    ok,
)
from ...kernel.records import AttemptUpdate, JobRecord, RunRecord
from ...kernel.state import (
    JOB_TERMINAL,
    BoxEvent,
    JobEvent,
    JobPhase,
    job_event_from_report,
    job_transition,
)
from ...remote.client import AgentError, ProviderUnreachable, idempotency_key
from ...store.files import atomic_write
from ..attach import Attached, attach, find
from ..env import WriteEnv
from .down import close_box
from .lifecycle import apply, close_verified, finish_run
from .transfer import get_one

UNREACHABLE_MIN = 20.0
FAILURE_LOG_MAX = 256 * 1024
FAILURE_PREVIEW_MAX = 8000
FAILURE_HEAD_CHARS = 3500
FAILURE_TAIL_CHARS = 4500


def _set_phase(
    env: WriteEnv, record: RunRecord, name: JobName, phase: JobPhase, code: int | None
) -> None:
    with env.writer().write_tx() as tx:
        tx.set_job_phase(record.run, name, phase, code)


def submit(
    env: WriteEnv, box: Attached, name: JobName, cmd: str, resume: bool, budget: ExecutionBudget
) -> dict[str, Any]:
    key = idempotency_key(box.record.run, name, cmd)
    with env.writer().write_tx() as tx:
        job = tx.record_job(
            JobRecord(
                run=box.record.run,
                name=name,
                cmd_sha256=hashlib.sha256(cmd.encode()).hexdigest(),
                idempotency_key=key,
                submitted=env.clock.now(),
                phase=JobPhase.SUBMITTED,
            )
        )
    if job.idempotency_key != key:
        raise InvalidInput(
            f"job {name} already exists on {box.record.name} with another command",
            [f"barge job {box.record.name} {name}", "pick another job name"],
        )
    try:
        answer = box.client.run(name, cmd, resume, key, budget)
    except AgentError as exc:
        if exc.status == 409:
            raise InvalidInput(
                f"job {name} already exists on {box.record.name} with another command",
                [f"barge job {box.record.name} {name}"],
            ) from None
        raise
    _set_phase(env, box.record, name, job_transition(job.phase, JobEvent.AGENT_ACCEPTED), None)
    return {
        "job": name,
        "box": box.record.name,
        "existing": bool(answer.get("existing")),
        "pid": answer.get("pid"),
    }


def exec_job(
    env: WriteEnv, name: BoxName, job: JobName, cmd: str, resume: bool, budget: ExecutionBudget
) -> Outcome:
    box = attach(env, name)
    data = submit(env, box, job, cmd, resume, budget)
    return ok(data, f"job {job} on {name}")


def kill(env: WriteEnv, name: BoxName, job: JobName, budget: ExecutionBudget) -> Outcome:
    box = attach(env, name)
    answer = box.client.kill(job, budget)
    if answer.get("state") == "killing":
        _set_phase(env, box.record, job, JobPhase.KILLING, None)
    data = {
        "box": name,
        "job": job,
        "state": answer.get("state"),
        "already": bool(answer.get("already")),
    }
    if data["already"]:
        state = data["state"] or "ended"
        return ok(data, f"job {job} on {box.record.name} is already {state}")
    return ok(data)


@dataclass
class Waited:
    phase: JobPhase
    exit_code: int | None
    log: str = ""
    restarts: int = 0
    reason: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


def _check_boot(env: WriteEnv, box: Attached, budget: ExecutionBudget) -> int:
    health = box.client.health(budget.within(60))
    fresh = find(env, box.record.name)
    cur = fresh.ready
    if cur is not None and health.boot_id != cur.boot_id:
        restarts = cur.restarts + 1
        apply(
            env,
            fresh.run,
            cur.epoch,
            BoxEvent.HEALTH_OK,
            AttemptUpdate(boot_id=health.boot_id, restarts=restarts),
        )
        kept = (
            "persistent volume kept /w"
            if fresh.spec.persist
            else "no persistent volume, /w was wiped"
        )
        env.say(f"!! container restarted (boot {health.boots}, up {round(health.uptime)}s). {kept}")
        return restarts
    return cur.restarts if cur is not None else 0


def watch(
    env: WriteEnv,
    box: Attached,
    job: JobName,
    budget: ExecutionBudget,
    every: float,
    unreachable_min: float,
) -> Waited:
    phase = JobPhase.SUBMITTED
    restarts = 0
    unreachable_since: float | None = None
    rates = env.rates()
    while True:
        record = find(env, box.record.name)
        now = env.clock.now()
        if record.ended is not None or record.ready is None:
            return Waited(job_transition(phase, JobEvent.BOX_CLOSED), None, reason="the box closed")
        if now >= record.deadline:
            result = close_verified(
                env, record.run, record.ready.epoch, budget, BoxEvent.DEADLINE_REACHED
            )
            if result.verified:
                finish_run(env, record.run, "closed at the --hours limit")
            raise DeadlineExceeded(
                f"the {record.spec.hours:g}h limit ran out while the job was running",
                [f"barge receipt {record.name}"],
            )
        if budget_exhausted(record.cost(), rates, now + every):
            result = close_verified(
                env, record.run, record.ready.epoch, budget, BoxEvent.BUDGET_EXHAUSTED
            )
            if result.verified:
                finish_run(env, record.run, "closed at the --budget cap")
            raise BudgetExceeded(
                f"--budget ${record.spec.budget_usd:.2f} reached; the box is "
                f"{'closed' if result.verified else 'closing, not yet confirmed'}",
                [f"barge receipt {record.name}"],
            )
        try:
            restarts = _check_boot(env, box, budget)
            info = box.client.job(job, budget.within(60), tail=4000)
            unreachable_since = None
        except (ProviderUnreachable, TransientError) as exc:
            unreachable_since = unreachable_since or now
            if now - unreachable_since > unreachable_min * 60:
                raise BoxUnreachable(
                    f"box {record.name} stopped answering for {unreachable_min:g} min ({exc}); "
                    "it may still be billing",
                    [f"barge status {record.name}", f"barge down {record.name}"],
                ) from None
            budget.sleep(every)
            continue
        if info is None:
            reader = env.reader()
            try:
                recorded = any(item.name == job for item in reader.jobs(record.run))
            finally:
                reader.close()
            if not recorded:
                raise NotFound(f"no job {job} on {record.name}", [f"barge jobs {record.name}"])
            return Waited(
                job_transition(phase, JobEvent.REPORT_LOST),
                None,
                restarts=restarts,
                reason="the agent has no record of the job",
            )
        event = job_event_from_report(str(info.get("state")), info.get("exit"))
        phase = job_transition(phase, event)
        if phase in JOB_TERMINAL:
            _set_phase(env, record, job, phase, info.get("exit"))
            return Waited(phase, info.get("exit"), str(info.get("log") or ""), restarts)
        budget.sleep(every)


def _job_label(job: JobName) -> str:
    return "job" if job == "job" else f"job {job}"


def _format_failure_preview(text: str, saved_path: Path | None) -> str:
    if len(text) <= FAILURE_PREVIEW_MAX:
        return text
    omitted = len(text) - (FAILURE_HEAD_CHARS + FAILURE_TAIL_CHARS)
    note = f"; full log saved to {saved_path}" if saved_path is not None else ""
    return (
        f"{text[:FAILURE_HEAD_CHARS]}\n"
        f"... ({omitted} chars omitted{note}) ...\n"
        f"{text[-FAILURE_TAIL_CHARS:]}"
    )


def save_failure_log(
    env: WriteEnv, box: Attached, job: JobName, fallback: str, budget: ExecutionBudget
) -> tuple[str, Path | None]:
    raw_bytes: bytes | None = None
    log_rel = rel_remote_path(f"jobs/{job}.log")
    try:
        stat = box.client.stat(log_rel, budget.within(30))
        if stat is not None and not bool(stat.get("isdir")):
            size = int(stat.get("size") or 0)
            if size > 0:
                start = max(0, size - FAILURE_LOG_MAX)
                chunks: list[bytes] = []
                offset = start
                while offset < size:
                    piece = box.client.read_bytes(
                        log_rel, offset, min(FAILURE_LOG_MAX, size - offset), budget.within(30)
                    )
                    if not piece:
                        break
                    chunks.append(piece)
                    offset += len(piece)
                raw_bytes = b"".join(chunks)
    except (ProviderUnreachable, TransientError, AgentError, DeadlineExceeded):
        raw_bytes = None
    full_text = raw_bytes.decode("utf-8", "replace") if raw_bytes is not None else fallback
    saved: Path | None = None
    if full_text:
        target = env.root / "logs" / f"{box.record.name}-{job}.log"
        try:
            atomic_write(target, full_text.encode("utf-8"), 0o600)
            saved = target
        except OSError:
            saved = None
    return _format_failure_preview(full_text, saved), saved


def _job_failure(job: JobName, waited: Waited) -> Failure | None:
    label = _job_label(job)
    if waited.phase is JobPhase.SUCCEEDED:
        return None
    if waited.phase is JobPhase.FAILED:
        return JobFailed(
            f"{label} failed with exit {waited.exit_code}", data={"job_exit": waited.exit_code}
        )
    if waited.phase is JobPhase.KILLED:
        return JobFailed(f"{label} was killed", data={"job_exit": waited.exit_code})
    return JobLost(
        f"{label} is gone ({waited.reason or 'most likely the container restarted'})",
        ["use --persist and exec --resume for long jobs"],
    )


def wait(
    env: WriteEnv,
    name: BoxName,
    job: JobName,
    gets: list[str],
    close: bool,
    every: float,
    unreachable_min: float,
    budget: ExecutionBudget,
    *,
    keep_on_fail: bool = False,
) -> Outcome:
    box = attach(env, name)
    failure: Failure | None = None
    data: dict[str, Any] = {"box": name, "job": job}
    try:
        waited = watch(env, box, job, budget, every, unreachable_min)
        data.update(
            job_phase=waited.phase.value, job_exit=waited.exit_code, restarts=waited.restarts
        )
        failure = _job_failure(job, waited)
        if waited.phase in (JobPhase.FAILED, JobPhase.KILLED):
            preview, log_path = save_failure_log(env, box, job, waited.log, budget)
            if preview:
                data["log"] = preview
                env.say(preview.rstrip())
            if log_path is not None:
                data["log_path"] = str(log_path)
                env.say(f"full log saved to {log_path}")
        else:
            if close:
                _, log_path = save_failure_log(env, box, job, waited.log, budget)
                if log_path is not None:
                    data["log_path"] = str(log_path)
            if waited.log:
                env.say(waited.log.rstrip())
    except (BudgetExceeded, BoxUnreachable) as exc:
        failure = exc
    except BaseException:
        if close:
            try:
                close_box(env, find(env, name), budget, "wait cleanup", [])
            except BaseException:
                pass
        raise
    outputs: list[str] = []
    download_errors: list[str] = []
    if not isinstance(failure, BudgetExceeded):
        for pair in gets:
            remote, _, local = pair.partition(":")
            try:
                got = get_one(env, box, remote, local or None, budget)
                outputs.append(got["path"])
                env.say(f"got {got['path']} {got['bytes']} bytes, checksum ok")
            except Failure as exc:
                download_errors.append(f"{remote}: {exc.message}")
    data["outputs"] = outputs
    if download_errors:
        data["download_errors"] = download_errors
    should_close = close and not (keep_on_fail and failure is not None)
    if close and not should_close:
        data["kept_open"] = True
        env.say(f"box {name} kept open (--keep-on-fail); run `barge down {name}` when done")
    if should_close:
        try:
            closed = close_box(env, find(env, name), budget, "wait --down", outputs)
            data["receipt"] = dict(closed.data)
        except CloseUnconfirmed as exc:
            data["receipt"] = exc.data
            raise CloseUnconfirmed(exc.message, exc.next_steps, data) from None
    if failure is not None:
        failure.data.update(data)
        raise failure
    if download_errors:
        raise DownloadFailed("; ".join(download_errors), [f"barge files {name}"], data)
    return ok(data, f"{_job_label(job)} succeeded")
