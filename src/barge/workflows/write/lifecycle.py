from __future__ import annotations

from dataclasses import dataclass, field

from ...akash.console import NotFoundOnConsole
from ...akash.ops import DefinitiveError, TransientError, once, retry
from ...kernel.accounting import Rates, attempt_spend
from ...kernel.budget import ExecutionBudget
from ...kernel.ids import Dseq, RunId
from ...kernel.outcome import DeadlineExceeded
from ...kernel.records import AttemptRecord, AttemptUpdate, LedgerRow, RunRecord
from ...kernel.state import BoxEvent, BoxPhase, Effect
from ...kernel.tags import Owner, read_tag
from ...store.db import WriteTx
from ...store.liveness import owner_running
from ..env import WriteEnv

CLOSE_POLL_S = 3.0


def ledger_row(run: RunRecord, attempt: AttemptRecord, rates: Rates, now: float) -> LedgerRow:
    spend = attempt_spend(attempt.cost(), rates, now)
    ready_after = (
        round(attempt.ready_at - attempt.created, 1) if attempt.ready_at is not None else None
    )
    boot_s = (
        round(attempt.ready_at - attempt.leased_at, 1)
        if attempt.ready_at is not None and attempt.leased_at is not None
        else None
    )
    return LedgerRow(
        run.run,
        attempt.epoch,
        {
            "kind": "box" if attempt.ready_at is not None else "attempt",
            "id": run.name,
            "run_id": run.run,
            "epoch": attempt.epoch,
            "backend": "akash",
            "dseq": attempt.dseq or "",
            "provider": attempt.provider,
            "gpu": attempt.gpu or run.spec.gpu_label,
            "image": run.spec.image,
            "uact": attempt.uact,
            "usd_hr": round(rates.usd_hr(attempt.uact), 6),
            "block_seconds": rates.block.seconds,
            "block_source": rates.block.source,
            "created": attempt.created,
            "leased_at": attempt.leased_at,
            "ready_after_s": ready_after,
            "boot_s": boot_s,
            "restarts": attempt.restarts,
            "start_failed": attempt.ready_at is None,
            "closed": attempt.closed_at if attempt.closed_at is not None else now,
            "phase": attempt.phase.value,
            "est_cost_usd": round(spend, 6),
            "cause": attempt.cause or None,
            "note": attempt.reason,
        },
    )


@dataclass
class Step:
    attempt: AttemptRecord
    effects: tuple[Effect, ...]


def apply_in(
    tx: WriteTx,
    run: RunId,
    epoch: int,
    event: BoxEvent,
    update: AttemptUpdate | None,
    rates: Rates,
    now: float,
) -> Step:
    attempt, effects = tx.apply(run, epoch, event, update)
    if Effect.LEDGER_ROW in effects:
        record = tx.run(run)
        assert record is not None
        tx.append_ledger(ledger_row(record, attempt, rates, now), now)
    return Step(attempt, effects)


def apply(
    env: WriteEnv,
    run: RunId,
    epoch: int,
    event: BoxEvent,
    update: AttemptUpdate | None = None,
) -> Step:
    rates = env.rates()
    now = env.clock.now()
    with env.writer().write_tx() as tx:
        return apply_in(tx, run, epoch, event, update, rates, now)


@dataclass
class CloseResult:
    attempt: AttemptRecord
    verified: bool
    detail: str = ""


def close_verified(
    env: WriteEnv, run: RunId, epoch: int, budget: ExecutionBudget, reason: BoxEvent
) -> CloseResult:
    step = apply(env, run, epoch, reason)
    attempt = step.attempt
    if attempt.terminal:
        return CloseResult(attempt, attempt.phase is BoxPhase.CLOSED)
    if attempt.dseq is None:
        return CloseResult(attempt, False, "the deployment id is not known yet")
    console = env.console()
    window = budget.within(env.settings.close_verify_s)
    last = "no answer"
    try:
        once(console.close_deployment(attempt.dseq), window)
    except (TransientError, DefinitiveError, DeadlineExceeded) as exc:
        last = f"close request failed: {exc}"
    while not window.expired():
        try:
            view = retry(console.deployment(attempt.dseq), window)
        except NotFoundOnConsole:
            apply(env, run, epoch, BoxEvent.CHAIN_MISSING)
            last = "the Console answered 404, which is not proof of a close"
        except (DeadlineExceeded, DefinitiveError) as exc:
            last = str(exc)
            break
        else:
            if view.closed:
                done = apply(
                    env,
                    run,
                    epoch,
                    BoxEvent.CHAIN_CLOSED,
                    AttemptUpdate(closed_at=env.clock.now()),
                )
                return CloseResult(done.attempt, True)
            apply(env, run, epoch, BoxEvent.CHAIN_ACTIVE)
            last = f"still {view.state}"
            try:
                once(console.close_deployment(attempt.dseq), window)
            except (TransientError, DefinitiveError, DeadlineExceeded) as exc:
                last = f"close request failed: {exc}"
        window.sleep(CLOSE_POLL_S)
    timed_out = apply(env, run, epoch, BoxEvent.CLOSE_TIMEOUT)
    if timed_out.attempt.phase is BoxPhase.CLOSED:
        return CloseResult(timed_out.attempt, True)
    return CloseResult(
        timed_out.attempt,
        False,
        f"deployment {attempt.dseq} did not confirm closed ({last}); it may still bill",
    )


def finish_run(env: WriteEnv, run: RunId, note: str) -> bool:
    with env.writer().write_tx() as tx:
        record = tx.run(run)
        if record is None or not record.all_terminal:
            return False
        return tx.end_run(run, env.clock.now(), note)


@dataclass
class Reconciled:
    closed: list[str] = field(default_factory=list)
    unconfirmed: list[str] = field(default_factory=list)
    orphans: list[str] = field(default_factory=list)
    stale_starts: list[str] = field(default_factory=list)
    freed: list[str] = field(default_factory=list)
    foreign: list[str] = field(default_factory=list)
    unknown: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def observe_closed(
    env: WriteEnv, run: RunId, epoch: int, which: Dseq, budget: ExecutionBudget
) -> bool:
    try:
        view = retry(env.console().deployment(which), budget)
    except NotFoundOnConsole:
        apply(env, run, epoch, BoxEvent.CHAIN_MISSING)
        return False
    except (DefinitiveError, DeadlineExceeded):
        return False
    if not view.closed:
        apply(env, run, epoch, BoxEvent.CHAIN_ACTIVE)
        return False
    apply(env, run, epoch, BoxEvent.CHAIN_CLOSED, AttemptUpdate(closed_at=env.clock.now()))
    return True


def _close_stale(
    env: WriteEnv, record: RunRecord, epoch: int, budget: ExecutionBudget, out: Reconciled
) -> None:
    result = close_verified(env, record.run, epoch, budget, BoxEvent.CANCEL)
    label = result.attempt.dseq or record.name
    (out.closed if result.verified else out.unconfirmed).append(label)
    if result.verified and finish_run(env, record.run, "starter died; closed by reconcile"):
        out.freed.append(record.name)


def _owned_stale(record: RunRecord, which: Dseq) -> bool:
    """True when an active deployment is a leftover this installation owns.

    A run that already ended, an attempt that is not the live run's current attempt,
    or a current attempt that is already terminal all leave the deployment behind.
    """
    if record.ended is not None:
        return True
    cur = record.current
    if cur is None:
        return True
    if cur.dseq != which:
        return True
    return cur.terminal


def reconcile(env: WriteEnv, budget: ExecutionBudget, apply_changes: bool) -> Reconciled:
    out = Reconciled()
    console = env.console()
    active = retry(console.active(), budget)
    active_dseqs = {d.dseq for d in active}
    reader = env.reader()
    try:
        live = reader.live_runs()
        known = {item.dseq: reader.run_for_dseq(item.dseq) for item in active}
    finally:
        reader.close()
    live_ids = {record.run for record in live}
    now = env.clock.now()
    tagged: dict[str, Dseq] = {}
    for item in active:
        owner = known.get(item.dseq)
        if owner is not None:
            if _owned_stale(owner, item.dseq):
                out.orphans.append(item.dseq)
                if apply_changes:
                    verified = close_orphan(env, owner.run, item.dseq, budget)
                    (out.closed if verified else out.unconfirmed).append(item.dseq)
            continue
        try:
            view = retry(console.deployment(item.dseq), budget)
        except (NotFoundOnConsole, DefinitiveError, DeadlineExceeded) as exc:
            out.errors.append(f"{item.dseq}: {exc}")
            continue
        tag = read_tag(view.sdl, env.installation)
        if tag.owner is Owner.OTHER_INSTALL:
            out.foreign.append(f"{item.dseq}:{tag.run}")
        elif tag.owner is Owner.BARGE_UNKNOWN:
            out.unknown.append(item.dseq)
        elif tag.owner is Owner.THIS_INSTALL and tag.run is not None:
            tagged[tag.run] = item.dseq
    for record in live:
        if owner_running(env.root, record.run):
            tagged.pop(record.run, None)
            continue
        if not record.attempts:
            if now > record.created + env.settings.orphan_grace_s:
                if record.name not in out.stale_starts:
                    out.stale_starts.append(record.name)
                if apply_changes:
                    with env.writer().write_tx() as tx:
                        if tx.end_run(record.run, now, "start never made an attempt"):
                            out.freed.append(record.name)
            continue
        non_terminal = [a for a in record.attempts if not a.terminal]
        if not non_terminal:
            if apply_changes and finish_run(env, record.run, "all attempts closed"):
                out.freed.append(record.name)
            continue
        has_live_ready = any(
            a.phase is BoxPhase.READY and (a.dseq is None or a.dseq in active_dseqs)
            for a in non_terminal
        )
        for att in non_terminal:
            if att.phase in (BoxPhase.CREATING, BoxPhase.CREATE_UNKNOWN):
                found = tagged.pop(record.run, None)
                if found is not None:
                    out.orphans.append(found)
                    if apply_changes:
                        apply(env, record.run, att.epoch, BoxEvent.POST_AMBIGUOUS)
                        apply(
                            env,
                            record.run,
                            att.epoch,
                            BoxEvent.DEPLOYMENT_CREATED,
                            AttemptUpdate(dseq=found),
                        )
                        _close_stale(env, record, att.epoch, budget, out)
                elif now > att.created + env.settings.orphan_grace_s:
                    if not has_live_ready and record.name not in out.stale_starts:
                        out.stale_starts.append(record.name)
                    if apply_changes:
                        apply(env, record.run, att.epoch, BoxEvent.POST_AMBIGUOUS)
                        apply(env, record.run, att.epoch, BoxEvent.DEPLOYMENT_ABSENT)
                continue
            duplicate = tagged.pop(record.run, None)
            if duplicate is not None and duplicate != att.dseq:
                out.orphans.append(duplicate)
                if apply_changes:
                    verified = close_orphan(env, record.run, duplicate, budget)
                    (out.closed if verified else out.unconfirmed).append(duplicate)
            if att.phase is BoxPhase.INTENT:
                if not has_live_ready and record.name not in out.stale_starts:
                    out.stale_starts.append(record.name)
                if apply_changes:
                    apply(env, record.run, att.epoch, BoxEvent.CLOSE_REQUESTED)
                continue
            if att.phase is BoxPhase.READY:
                gone = att.dseq is not None and att.dseq not in active_dseqs
                if gone and apply_changes and att.dseq is not None:
                    observe_closed(env, record.run, att.epoch, att.dseq, budget)
                continue
            out.orphans.append(att.dseq or record.name)
            if apply_changes:
                _close_stale(env, record, att.epoch, budget, out)
        if (
            apply_changes
            and finish_run(env, record.run, "reconciled")
            and record.name not in out.freed
        ):
            out.freed.append(record.name)
    for run, which in tagged.items():
        if RunId(run) in live_ids:
            continue
        out.orphans.append(which)
        if apply_changes:
            verified = close_orphan(env, RunId(run), which, budget)
            (out.closed if verified else out.unconfirmed).append(which)
    return out


def close_orphan(env: WriteEnv, run: RunId, which: Dseq, budget: ExecutionBudget) -> bool:
    console = env.console()
    window = budget.within(env.settings.close_verify_s)
    try:
        once(console.close_deployment(which), window)
    except (TransientError, DefinitiveError, DeadlineExceeded):
        pass
    while not window.expired():
        try:
            view = retry(console.deployment(which), window)
        except (NotFoundOnConsole, DefinitiveError, DeadlineExceeded):
            window.sleep(CLOSE_POLL_S)
            continue
        if view.closed:
            now = env.clock.now()
            with env.writer().write_tx() as tx:
                tx.append_ledger(
                    LedgerRow(
                        RunId(f"orphan:{which}"),
                        0,
                        {
                            "kind": "orphan",
                            "id": f"orphan-{which}",
                            "run_id": run,
                            "dseq": which,
                            "closed": now,
                            "start_failed": True,
                            "est_cost_usd": 0.0,
                            "note": "orphan of this installation closed by reconcile; cost "
                            "unknown locally, see `barge cost` for the billed amount",
                            "cause": "orphan",
                        },
                    ),
                    now,
                )
            return True
        window.sleep(CLOSE_POLL_S)
    return False
