from __future__ import annotations

import secrets
from dataclasses import replace
from pathlib import Path
from typing import Any

from ...akash.ops import DefinitiveError, TransientError, retry
from ...kernel.budget import ExecutionBudget
from ...kernel.diagnose import diagnose, market_from_prices
from ...kernel.ids import BoxName, JobName, run_id, run_token
from ...kernel.outcome import (
    AkashRejected,
    CloseUnconfirmed,
    DeadlineExceeded,
    Failure,
    InvalidInput,
    NoOffer,
    Outcome,
    SetupFailed,
    ok,
)
from ...kernel.records import RunRecord
from ...kernel.sdl import render
from ...kernel.spec import BoxSpec
from ...kernel.state import BoxEvent, BoxPhase, JobPhase
from ...store.liveness import hold, this_owner
from ..attach import attach
from ..env import WriteEnv
from .down import close_box
from .jobs import save_failure_log, submit, wait, watch
from .lifecycle import close_verified, finish_run, reconcile
from .transfer import put
from .up import Starter, _bids, _post, _resolve_models, start_box

QUOTE_HOURS = 1.0
DEADLINE_GRACE_S = 120.0


def gc(env: WriteEnv, yes: bool, budget: ExecutionBudget) -> Outcome:
    try:
        found = reconcile(env, budget, apply_changes=yes)
    except (DeadlineExceeded, TransientError) as exc:
        raise AkashRejected(
            f"could not reach Akash Console to run gc: {exc}", ["barge doctor"]
        ) from None
    reader = env.reader()
    try:
        expired = [
            r
            for r in reader.live_runs()
            if r.ready is not None and env.clock.now() > r.deadline + DEADLINE_GRACE_S
        ]
    finally:
        reader.close()
    closed_now: list[str] = []
    for record in expired:
        if not yes:
            continue
        try:
            close_box(env, record, budget, "gc", [])
            closed_now.append(record.name)
        except CloseUnconfirmed:
            found.unconfirmed.append(record.name)
    data: dict[str, Any] = {
        "applied": yes,
        "closed": found.closed + closed_now,
        "would_close": [] if yes else found.orphans + [r.name for r in expired],
        "freed_names": found.freed,
        "unconfirmed": found.unconfirmed,
        "foreign": found.foreign,
        "unknown_owner": found.unknown,
        "errors": found.errors,
    }
    if found.unconfirmed:
        raise CloseUnconfirmed(
            f"{len(found.unconfirmed)} close(s) not confirmed: {', '.join(found.unconfirmed)}",
            ["barge gc --yes", "barge canary"],
            data,
        )
    return ok(data)


def quote(env: WriteEnv, spec: BoxSpec, budget: ExecutionBudget) -> Outcome:
    spec = _resolve_models(env, spec, budget)
    now = env.clock.now()
    record = RunRecord(
        run=run_id(env.installation, run_token(secrets.token_hex(8))),
        name=BoxName("quote"),
        kind="quote",
        spec=spec,
        created=now,
        deadline=now + QUOTE_HOURS * 3600,
        owner=this_owner(),
    )
    lease = hold(env.root, record.run)
    if lease is None:
        raise InvalidInput(f"could not take the liveness lock for {record.run}")
    try:
        with env.writer().write_tx() as tx:
            tx.create_run(record)
            epoch = tx.add_attempt(record.run, now, now + QUOTE_HOURS * 3600)
    except BaseException:
        lease.release()
        raise
    rates = env.rates()
    s = Starter(env, record, rates, budget, now)
    offers = []
    try:
        sdl = render(
            spec,
            token=secrets.token_hex(16),
            run=record.run,
            uact_ceiling=rates.uact_ceiling(spec.max_usd_hr),
            agent_source=env.agent_source,
        )
        which = _post(s, s.fresh().attempts[epoch], sdl, QUOTE_HOURS)
        s.say(f"quote deployment {which} created, collecting bids for {env.settings.bid_wait_s:g}s")
        offers = [b.offer for b in _bids(s, epoch, which)]
    finally:
        try:
            attempt = s.fresh().attempts[epoch]
            if not attempt.terminal and attempt.phase is not BoxPhase.INTENT:
                result = close_verified(env, record.run, epoch, budget, BoxEvent.CLOSE_REQUESTED)
                if not result.verified:
                    raise CloseUnconfirmed(result.detail, ["barge gc --yes"])
            elif attempt.phase is BoxPhase.INTENT:
                close_verified(env, record.run, epoch, budget, BoxEvent.CLOSE_REQUESTED)
        finally:
            finish_run(env, record.run, "quote")
            if lease is not None:
                lease.release()
    deny = set(spec.deny_providers) | set(env.settings.deny_providers)
    usable = [o for o in offers if o.provider not in deny and o.usd_hr <= spec.max_usd_hr + 1e-9]
    data: dict[str, Any] = {
        "bids": [{**o.to_dict(), "denied": o.provider in deny} for o in offers],
        "block_seconds": rates.block.seconds,
        "block_source": rates.block.source,
    }
    if usable:
        return ok(data, f"{len(usable)} usable bid(s)")
    market = None
    if spec.gpus:
        try:
            market = market_from_prices(retry(env.console().gpu_prices(), budget.within(30)))
        except (DeadlineExceeded, DefinitiveError):
            market = None
    found = diagnose(spec, offers, deny, market)
    raise NoOffer(found.message(), found.next_steps, data)


def _setup_needs_puts(setup: str, puts: list[str]) -> bool:
    """True when --setup references a file uploaded via --put in `barge run`."""
    if not setup.strip() or not puts:
        return False
    for pair in puts:
        local, _, remote = pair.partition(":")
        candidates = {Path(local).name}
        if remote:
            cleaned = remote.strip("/")
            if cleaned:
                candidates.add(cleaned)
                candidates.add(Path(cleaned).name)
        for token in candidates:
            if token and token in setup:
                return True
    return False


def run(
    env: WriteEnv,
    name: BoxName,
    spec: BoxSpec,
    puts: list[str],
    cmd: str,
    gets: list[str],
    resume: bool,
    every: float,
    unreachable_min: float,
    budget: ExecutionBudget,
) -> Outcome:
    defer_setup = _setup_needs_puts(spec.setup, puts)
    boot_spec = replace(spec, setup="") if defer_setup else spec
    record = start_box(env, name, boot_spec, budget)
    try:
        for pair in puts:
            local, _, remote = pair.partition(":")
            put(env, name, local, remote or None, budget)
        box = attach(env, name)
        if defer_setup:
            env.say(f"{name}: running --setup after --put uploads")
            submit(env, box, JobName("setup"), spec.setup, False, budget)
            setup_res = watch(env, box, JobName("setup"), budget, min(every, 5.0), unreachable_min)
            if setup_res.phase is not JobPhase.SUCCEEDED:
                preview, log_path = save_failure_log(
                    env, box, JobName("setup"), setup_res.log, budget
                )
                if preview:
                    env.say(preview.rstrip())
                if log_path is not None:
                    env.say(f"full setup log saved to {log_path}")
                extra: dict[str, Any] = {"setup_exit": setup_res.exit_code}
                if log_path is not None:
                    extra["log_path"] = str(log_path)
                raise SetupFailed(
                    f"setup failed with exit {setup_res.exit_code}",
                    data=extra,
                )
            tail = [ln for ln in setup_res.log.splitlines() if ln.strip()][-10:]
            for line in tail:
                env.say(f"  {line}")
        submit(env, box, JobName("job"), cmd, resume, budget)
    except BaseException as exc:
        try:
            closed = close_box(env, record, budget, "run cleanup", [])
            if isinstance(exc, Failure):
                exc.data["receipt"] = dict(closed.data)
        except Failure as close_exc:
            env.say(f"could not confirm the close after a failed run: {close_exc.message}")
        raise
    return wait(env, name, JobName("job"), gets, True, every, unreachable_min, budget)
