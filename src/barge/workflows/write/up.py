from __future__ import annotations

import math
import secrets
from dataclasses import dataclass

from ...akash import registry
from ...akash.clock import utc_day
from ...akash.console import Bid, NotFoundOnConsole
from ...akash.ops import DefinitiveError, TransientError, once, retry
from ...kernel import images
from ...kernel.accounting import (
    Rates,
    attempt_spend,
    budget_exhausted,
    runtime_hours_for_attempt,
    runtime_limit_hours,
)
from ...kernel.budget import ExecutionBudget
from ...kernel.decisions import (
    ProviderHistory,
    choose_offer,
    provider_history,
    rank_offers,
    why_chosen,
)
from ...kernel.diagnose import diagnose, market_from_prices, providers_from_api
from ...kernel.ids import BoxName, Dseq, RunId, run_id, run_token
from ...kernel.outcome import (
    AkashRejected,
    BootFailed,
    BoxUnreachable,
    BudgetExceeded,
    Cancelled,
    CloseUnconfirmed,
    DeadlineExceeded,
    InvalidInput,
    NoOffer,
    SetupFailed,
    StartFailed,
)
from ...kernel.records import AttemptRecord, AttemptUpdate, RunRecord
from ...kernel.sdl import boot_verdict, render
from ...kernel.spec import ANY_GPU, BoxSpec
from ...kernel.state import BoxEvent, BoxPhase
from ...kernel.tags import Owner, read_tag
from ...store.db import NameTaken
from ...store.files import atomic_write
from ...store.liveness import hold, owner_running, this_owner
from ..env import WriteEnv
from ..views import clock
from .lifecycle import apply, apply_in, close_verified, finish_run, reconcile

MIN_RUNTIME_S = 120.0
PROBE_TIMEOUT_S = 15.0
REPLICA_CHECK_S = 30.0
FIND_BY_TAG_S = 60.0
READY_PROBE_S = 30.0
MIN_BIDS = 3
EARLY_BIDS_S = 20.0
THIN_MIN_ELAPSED_S = 30.0
THIN_SETTLE_S = 25.0


class Retryable(Exception):
    pass


@dataclass
class Starter:
    env: WriteEnv
    record: RunRecord
    rates: Rates
    budget: ExecutionBudget
    t0: float
    root_run_id: RunId | None = None

    def say(self, text: str) -> None:
        self.env.say(f"[{clock(self.env.clock.now() - self.t0)}] {self.record.name}: {text}")

    def fresh(self) -> RunRecord:
        reader = self.env.reader()
        try:
            found = reader.run(self.record.run)
        finally:
            reader.close()
        assert found is not None
        self.record = found
        return found

    def _root_cancelled(self) -> bool:
        if self.root_run_id is None or self.root_run_id == self.record.run:
            return False
        reader = self.env.reader()
        try:
            root = reader.run(self.root_run_id)
        finally:
            reader.close()
        return root is not None and root.cancel is not None

    def stop_check(self, epoch: int) -> None:
        record = self.fresh()
        now = self.env.clock.now()
        if record.cancel is not None:
            result = close_verified(self.env, record.run, epoch, self.budget, BoxEvent.CANCEL)
            raise Cancelled(
                _stopped_by(record)
                + ("" if result.verified or result.attempt.dseq is None else f"; {result.detail}")
            )
        if self._root_cancelled():
            close_verified(self.env, record.run, epoch, self.budget, BoxEvent.CANCEL)
            raise Cancelled("stopped by a stop request")
        if now >= record.deadline:
            close_verified(self.env, record.run, epoch, self.budget, BoxEvent.DEADLINE_REACHED)
            raise DeadlineExceeded(f"the {record.spec.hours:g}h limit ran out while starting")
        if budget_exhausted(record.cost(), self.rates, now + self.env.settings.poll_s):
            close_verified(self.env, record.run, epoch, self.budget, BoxEvent.BUDGET_EXHAUSTED)
            raise BudgetExceeded(
                f"--budget ${record.spec.budget_usd:.2f} reached while starting; the box is closed"
            )

    def fail_close(self, epoch: int, cause: str, reason: str) -> None:
        apply(
            self.env,
            self.record.run,
            epoch,
            BoxEvent.START_FAILED,
            AttemptUpdate(cause=cause, reason=reason),
        )
        result = close_verified(
            self.env, self.record.run, epoch, self.budget, BoxEvent.START_FAILED
        )
        if not result.verified:
            raise CloseUnconfirmed(result.detail, ["barge ls", "barge gc --yes"])


def _resolve_models(env: WriteEnv, spec: BoxSpec, budget: ExecutionBudget) -> BoxSpec:
    if spec.cpu_only or spec.gpu_models != (ANY_GPU,):
        return spec
    models = retry(env.console().gpu_models(), budget.within(30))
    if not models:
        raise NoOffer("no nvidia models are listed right now; pin one with --gpu")
    return spec.with_models(tuple(models))


def _deny(env: WriteEnv, spec: BoxSpec) -> set[str]:
    return set(spec.deny_providers) | set(env.settings.deny_providers)


def _find_by_tag(s: Starter, known: set[Dseq]) -> Dseq | None:
    console = s.env.console()
    window = s.budget.within(FIND_BY_TAG_S)
    while not window.expired():
        try:
            for item in retry(console.active(), window):
                if item.dseq in known:
                    continue
                try:
                    view = retry(console.deployment(item.dseq), window)
                except NotFoundOnConsole:
                    continue
                tag = read_tag(view.sdl, s.env.installation)
                if tag.owner is Owner.THIS_INSTALL and tag.run == s.record.run:
                    return item.dseq
        except (DeadlineExceeded, DefinitiveError):
            return None
        window.sleep(s.env.settings.poll_s)
    return None


def _post(s: Starter, attempt: AttemptRecord, sdl: str, runtime_hours: float) -> Dseq:
    epoch = attempt.epoch
    step = apply(s.env, s.record.run, epoch, BoxEvent.POST_SENT)
    if step.attempt.phase is not BoxPhase.CREATING:
        raise Cancelled(_stopped_by(s.fresh()))
    try:
        which = once(s.env.console().create_deployment(sdl, runtime_hours), s.budget)
    except DefinitiveError as exc:
        apply(s.env, s.record.run, epoch, BoxEvent.POST_REJECTED, AttemptUpdate(reason=str(exc)))
        if exc.status in (401, 402, 403):
            raise AkashRejected(_akash_advice(exc), ["barge login", "barge doctor"]) from None
        raise StartFailed(f"Akash refused the deployment: {exc}") from None
    except (TransientError, DeadlineExceeded) as exc:
        apply(s.env, s.record.run, epoch, BoxEvent.POST_AMBIGUOUS, AttemptUpdate(reason=str(exc)))
        s.say(f"Akash did not confirm the deployment ({exc}); looking for it by its tag")
        known = {a.dseq for a in s.fresh().attempts if a.dseq is not None}
        found = _find_by_tag(s, known)
        if found is None:
            raise StartFailed(
                "Akash did not confirm the deployment and it is not listed. If it appears "
                "later, `barge gc --yes` closes it by its tag",
                ["barge ls", "barge gc --yes"],
            ) from None
        which = found
    apply(s.env, s.record.run, epoch, BoxEvent.DEPLOYMENT_CREATED, AttemptUpdate(dseq=which))
    return which


def _stopped_by(record: RunRecord) -> str:
    return (
        f"stopped by {record.cancel.describe()}" if record.cancel else "stopped by a stop request"
    )


def _akash_advice(exc: DefinitiveError) -> str:
    if exc.status == 402:
        return "Akash says insufficient funds. Top up at https://console.akash.network, then retry"
    return "the Akash key was rejected. Run `barge login` with a new Console API key"


def _bids(s: Starter, epoch: int, which: Dseq) -> list[Bid]:
    console = s.env.console()
    started = s.env.clock.now()
    last_change = started
    best_count = 0
    deny = _deny(s.env, s.record.spec)
    cap = s.record.spec.max_usd_hr + 1e-9
    found: list[Bid] = []
    while s.env.clock.now() - started < s.env.settings.bid_wait_s:
        s.stop_check(epoch)
        found = retry(console.bids(which, s.rates.usd_hr), s.budget.within(60))
        now = s.env.clock.now()
        if len(found) > best_count:
            best_count = len(found)
            last_change = now
        if len(found) >= MIN_BIDS and now - started > EARLY_BIDS_S:
            break
        has_usable = any(b.offer.provider not in deny and b.offer.usd_hr <= cap for b in found)
        if (
            has_usable
            and now - started >= THIN_MIN_ELAPSED_S
            and now - last_change >= THIN_SETTLE_S
        ):
            break
        s.budget.sleep(s.env.settings.bid_poll_s)
    return found


def _wait_uri(s: Starter, epoch: int, which: Dseq, deadline: float) -> str | None:
    console = s.env.console()
    while s.env.clock.now() < deadline:
        s.stop_check(epoch)
        try:
            view = retry(console.deployment(which), s.budget.within(60))
        except NotFoundOnConsole:
            apply(s.env, s.record.run, epoch, BoxEvent.CHAIN_MISSING)
            s.budget.sleep(s.env.settings.poll_s)
            continue
        if view.closed:
            return None
        uri = view.uri
        if uri:
            return uri if uri.startswith("http") else "https://" + uri
        if view.lease_closed:
            return None
        s.budget.sleep(s.env.settings.poll_s)
    return None


def _https(url: str) -> str:
    if url.startswith("http://") and not url.startswith(("http://127.0.0.1", "http://localhost")):
        return "https://" + url[len("http://") :]
    return url.rstrip("/")


def _wait_health(
    s: Starter, epoch: int, which: Dseq, url: str, token: str, deadline: float
) -> str | None:
    client = s.env.box(url, token)
    console = s.env.console()
    running_since: float | None = None
    ever_running = False
    next_check = 0.0
    seen = "no answer yet"
    while s.env.clock.now() < deadline:
        s.stop_check(epoch)
        health = client.probe(PROBE_TIMEOUT_S)
        if health is not None:
            return health.boot_id
        now = s.env.clock.now()
        if now >= next_check:
            next_check = now + REPLICA_CHECK_S
            try:
                replicas = retry(console.deployment(which), s.budget.within(60)).running_replicas
            except (NotFoundOnConsole, DefinitiveError, DeadlineExceeded):
                replicas = 0
            if replicas > 0:
                ever_running = True
                running_since = running_since or now
            verdict = boot_verdict(running_since, now, s.env.settings.agent_grace_s)
            if verdict:
                raise BootFailed(verdict)
            seen = (
                "container is running, waiting for the barge agent"
                if running_since
                else "downloading the image or starting the container"
            )
            s.say(f"booting: {seen}")
        s.budget.sleep(s.env.settings.poll_s)
    if not ever_running:
        raise BootFailed(
            "the container never started on this provider, so barge does not retry the "
            "same image elsewhere. Check that the image has sh and python3 or python, or "
            "pass --setup"
        )
    return None


def _wait_setup(s: Starter, epoch: int, url: str, token: str) -> None:
    from ...kernel.ids import job_name

    client = s.env.box(url, token)
    last = s.env.clock.now()
    while True:
        s.stop_check(epoch)
        info = client.job(job_name("setup"), s.budget.within(120), tail=4000)
        if info is None:
            return
        if info.get("state") != "running":
            if info.get("exit") == 0:
                tail = "\n".join(str(info.get("log") or "").strip().splitlines()[-10:])
                s.say("setup finished" + (f", last 10 lines:\n{tail}" if tail else ""))
                return
            full_log = str(info.get("log") or "")
            try:
                bigger = client.job(job_name("setup"), s.budget.within(15), tail=262144)
                if bigger and str(bigger.get("log") or ""):
                    full_log = str(bigger.get("log") or "")
            except (DeadlineExceeded, TransientError):
                pass
            log_path = s.env.root / "logs" / f"{s.record.name}-setup.log"
            if full_log:
                try:
                    atomic_write(log_path, full_log.encode("utf-8", "replace"))
                except OSError:
                    pass
            close = close_verified(s.env, s.record.run, epoch, s.budget, BoxEvent.CLOSE_REQUESTED)
            extra = {"log_path": str(log_path)} if full_log else {}
            raise SetupFailed(
                f"--setup exited {info.get('exit')}; the box is "
                f"{'closed' if close.verified else 'closing, not yet confirmed'}. Last output:\n"
                f"{full_log.strip()[-1500:]}",
                data=extra,
            )
        if s.env.clock.now() - last > 30:
            s.say(f"running setup ({info.get('elapsed', 0)}s)")
            last = s.env.clock.now()
        s.budget.sleep(min(5.0, s.env.settings.poll_s))


def _attempt(
    s: Starter,
    spec: BoxSpec,
    deny: set[str],
    prefer: str | None,
    timeout_min: float,
    history: dict[str, ProviderHistory],
    *,
    defer_setup: bool = False,
) -> AttemptRecord:
    record = s.fresh()
    now = s.env.clock.now()
    hours_left = max(0.0, (record.deadline - now) / 3600)
    runtime = runtime_hours_for_attempt(record.cost(), s.rates, now, hours_left)
    if runtime * 3600 < MIN_RUNTIME_S:
        if record.spec.budget_usd is not None and hours_left * 3600 >= MIN_RUNTIME_S:
            raise BudgetExceeded(
                f"--budget ${record.spec.budget_usd:.2f} leaves under {MIN_RUNTIME_S / 60:g} min "
                f"at ${spec.max_usd_hr:.2f}/h; raise --budget or lower --max-usd-hr"
            )
        raise DeadlineExceeded(f"the {spec.hours:g}h limit is used up")
    with s.env.writer().write_tx() as tx:
        epoch = tx.add_attempt(record.run, now, now + runtime_limit_hours(runtime) * 3600.0)
        current = tx.run(record.run)
        if current is not None and current.cancel is not None:
            apply_in(tx, record.run, epoch, BoxEvent.CANCEL, None, s.rates, now)
    if s.fresh().attempts[epoch].terminal:
        raise Cancelled(_stopped_by(s.record))
    token = secrets.token_hex(16)
    sdl = render(
        spec,
        token=token,
        run=record.run,
        uact_ceiling=s.rates.uact_ceiling(spec.max_usd_hr),
        agent_source=s.env.agent_source,
        defer_setup=defer_setup,
    )
    attempt = s.fresh().attempts[epoch]
    which = _post(s, attempt, sdl, round(runtime, 4))
    apply(s.env, record.run, epoch, BoxEvent.CHAIN_ACTIVE, AttemptUpdate(token=token))
    s.say(f"deployment {which} created, collecting offers")
    try:
        bids = _bids(s, epoch, which)
        offers = [b.offer for b in bids]
        chosen = choose_offer(offers, spec.max_usd_hr, deny, prefer, history)
        if chosen is None:
            market = None
            provs = None
            if spec.gpus:
                try:
                    market = market_from_prices(
                        retry(s.env.console().gpu_prices(), s.budget.within(30))
                    )
                except (DeadlineExceeded, DefinitiveError):
                    market = None
            try:
                provs = providers_from_api(retry(s.env.console().providers(), s.budget.within(15)))
            except (DeadlineExceeded, DefinitiveError):
                provs = None
            found = diagnose(spec, offers, deny, market, provs)
            result = close_verified(s.env, record.run, epoch, s.budget, BoxEvent.NO_OFFER)
            if not result.verified:
                raise CloseUnconfirmed(result.detail, ["barge ls", "barge gc --yes"])
            raise NoOffer(found.message(), found.next_steps)
        s.stop_check(epoch)
        try:
            once(s.env.console().create_lease(which, chosen), s.budget)
        except (TransientError, DefinitiveError, DeadlineExceeded) as exc:
            s.say(f"lease call said: {exc} (checking whether it exists)")
        leased_at = s.env.clock.now()
        apply(
            s.env,
            record.run,
            epoch,
            BoxEvent.LEASE_CREATED,
            AttemptUpdate(
                provider=chosen.provider,
                gpu=chosen.gpu_model,
                uact=chosen.uact,
                leased_at=leased_at,
            ),
        )
        s.stop_check(epoch)
        why = why_chosen(chosen, rank_offers(offers, spec.max_usd_hr, deny), history)
        s.say(
            f"leased {chosen.provider} {chosen.gpu_model} at ${chosen.usd_hr:.4f}/h "
            f"({chosen.uact:g} uact/block, {s.rates.block.seconds:g}s blocks, "
            f"{s.rates.block.source})" + (f". {why}" if why else "")
        )
        deadline = leased_at + timeout_min * 60
        uri = _wait_uri(s, epoch, which, deadline)
        if uri is None:
            raise Retryable(
                f"provider {chosen.provider} gave no address within {timeout_min:g} min"
            )
        url = _https(uri)
        apply(s.env, record.run, epoch, BoxEvent.URI_SEEN, AttemptUpdate(url=url))
        s.say("booting: waiting for the container")
        boot_id = _wait_health(s, epoch, which, url, token, deadline)
        if boot_id is None:
            raise Retryable(
                f"provider {chosen.provider} did not bring the box up within {timeout_min:g} min"
            )
        ready = apply(
            s.env,
            record.run,
            epoch,
            BoxEvent.HEALTH_OK,
            AttemptUpdate(boot_id=boot_id, ready_at=s.env.clock.now()),
        ).attempt
        if ready.phase is not BoxPhase.READY:
            raise Cancelled("box was closed while becoming ready")
        if spec.setup and not defer_setup:
            _wait_setup(s, epoch, url, token)
        return ready
    except Retryable as exc:
        s.fail_close(epoch, "provider", str(exc))
        raise
    except BootFailed as exc:
        s.fail_close(epoch, "image", str(exc))
        raise
    except (Cancelled, BudgetExceeded, DeadlineExceeded, NoOffer, SetupFailed, CloseUnconfirmed):
        attempt_now = s.fresh().attempts[epoch]
        if (
            attempt_now.dseq is not None
            and not attempt_now.terminal
            and attempt_now.phase not in (BoxPhase.CLOSING, BoxPhase.CLOSE_UNCONFIRMED)
        ):
            close_budget = (
                s.env.budget(s.env.settings.close_verify_s) if s.budget.expired() else s.budget
            )
            close_verified(s.env, record.run, epoch, close_budget, BoxEvent.CANCEL)
        raise
    except BaseException as exc:
        attempt_now = s.fresh().attempts[epoch]
        if not attempt_now.terminal:
            apply(
                s.env,
                record.run,
                epoch,
                BoxEvent.START_FAILED,
                AttemptUpdate(cause="client", reason=type(exc).__name__),
            )
            close_budget = (
                s.env.budget(s.env.settings.close_verify_s) if s.budget.expired() else s.budget
            )
            close_verified(s.env, record.run, epoch, close_budget, BoxEvent.CANCEL)
        raise


def _start(
    env: WriteEnv,
    record: RunRecord,
    budget: ExecutionBudget,
    *,
    defer_setup: bool = False,
) -> RunRecord:
    s = Starter(env, record, env.rates(), budget, env.clock.now())
    spec = _resolve_models(env, record.spec, budget)
    deny = _deny(env, spec)
    timeout_min = env.settings.start_timeout(spec.gpus)
    info = registry.inspect(env.transport, spec.image)
    if info is not None:
        if not env.settings.start_timeout_set:
            timeout_min = images.start_timeout_min(timeout_min, info.size_bytes)
        s.say(images.preflight_note(info, spec.max_usd_hr, timeout_min))
    reader = env.reader()
    try:
        history = provider_history(reader.ledger(), spec.image, env.clock.now())
    finally:
        reader.close()
    last = ""
    try:
        for _ in range(spec.retries + 1):
            try:
                _attempt(
                    s,
                    spec,
                    deny,
                    None,
                    timeout_min,
                    dict(history),
                    defer_setup=defer_setup,
                )
            except Retryable as exc:
                last = str(exc)
                failed = s.fresh().current
                if failed is not None and failed.provider:
                    deny.add(failed.provider)
                s.say(f"attempt failed and closed: {last}")
                continue
            ready = s.fresh()
            s.say(f"ready after {clock(env.clock.now() - s.t0)}")
            return ready
    except BaseException as exc:
        finish_run(env, record.run, f"start stopped: {exc}")
        raise
    finish_run(env, record.run, f"start failed: {last}")
    raise StartFailed(
        f"gave up after {spec.retries + 1} attempts: {last}",
        ["barge quote", "retry with a larger --start-timeout"],
    )


def _new_run(env: WriteEnv, name: BoxName, spec: BoxSpec) -> RunRecord:
    now = env.clock.now()
    return RunRecord(
        run=run_id(env.installation, run_token(secrets.token_hex(8))),
        name=name,
        kind="box",
        spec=spec,
        created=now,
        deadline=now + spec.hours * 3600,
        owner=this_owner(),
    )


def _ready_existing(env: WriteEnv, record: RunRecord) -> RunRecord:
    ready = record.ready
    assert ready is not None
    health = env.box(ready.url, ready.token).probe(READY_PROBE_S)
    if health is None:
        raise BoxUnreachable(
            f"box {record.name} is open but its agent did not answer; it is still billing",
            [f"barge status {record.name}", f"barge down {record.name}"],
        )
    if health.boot_id != ready.boot_id:
        apply(
            env,
            record.run,
            ready.epoch,
            BoxEvent.HEALTH_OK,
            AttemptUpdate(boot_id=health.boot_id, restarts=ready.restarts + 1),
        )
    return record


def _wait_for_other(env: WriteEnv, record: RunRecord, budget: ExecutionBudget) -> RunRecord | None:
    env.say(
        f"{record.name}: another barge process (pid {record.owner.pid}) is starting it; waiting"
    )
    while owner_running(env.root, record.run):
        if budget.expired():
            raise DeadlineExceeded(f"{record.name} was still starting in another process")
        budget.sleep(env.settings.poll_s)
    reader = env.reader()
    try:
        found = reader.run(record.run)
    finally:
        reader.close()
    if found is None or found.ended is not None or found.ready is None:
        return None
    return _ready_existing(env, found)


def start_box(
    env: WriteEnv,
    name: BoxName,
    spec: BoxSpec,
    budget: ExecutionBudget,
    *,
    defer_setup: bool = False,
) -> RunRecord:
    for _ in range(4):
        reader = env.reader()
        try:
            existing = reader.live_box(name)
        finally:
            reader.close()
        if existing is not None:
            if existing.ready is not None and not owner_running(env.root, existing.run):
                return _ready_existing(env, existing)
            if owner_running(env.root, existing.run):
                waited = _wait_for_other(env, existing, budget)
                if waited is not None:
                    return waited
                continue
            result = reconcile(env, budget.within(300), apply_changes=True)
            if existing.name not in result.freed:
                raise CloseUnconfirmed(
                    f"{name} has a start that died and its deployment is not confirmed closed",
                    [f"barge down {name}", "barge gc --yes"],
                )
            continue
        problem = daily_budget_problem(env, spec, False)
        if problem is not None:
            raise BudgetExceeded(problem)
        record = _new_run(env, name, spec)
        lease = hold(env.root, record.run)
        if lease is None:
            raise InvalidInput(f"could not take the liveness lock for {record.run}")
        try:
            with env.writer().write_tx() as tx:
                tx.create_run(record)
        except NameTaken:
            lease.release()
            continue
        except BaseException:
            lease.release()
            raise
        try:
            return _start(env, record, budget, defer_setup=defer_setup)
        finally:
            lease.release()
    raise StartFailed(f"could not claim the name {name}; another process keeps taking it")


PILOT_USD = 1.0


def daily_budget_problem(env: WriteEnv, spec: BoxSpec, require_pilot: bool) -> str | None:
    rates = env.rates()
    now = env.clock.now()
    reader = env.reader()
    try:
        rows = reader.ledger()
        live = [r for r in reader.live_runs() if r.kind == "box"]
    finally:
        reader.close()
    today = utc_day(now)
    if env.settings.budget_usd_per_day is not None:
        spent = sum(
            float(r.get("est_cost_usd") or 0)
            for r in rows
            if utc_day(float(r.get("closed") or r.get("created") or 0)) == today
        )
        committed = 0.0
        for r in live:
            open_attempts = tuple(a for a in r.cost().attempts if a.phase is not BoxPhase.CLOSED)
            pending = sum(attempt_spend(a, rates, math.inf) for a in open_attempts)
            if r.current is None or r.current.leased_at is None:
                committed += max(pending, r.spec.ceiling_usd)
            else:
                committed += pending
        worst = spec.ceiling_usd
        if spent + committed + worst > env.settings.budget_usd_per_day + 1e-9:
            return (
                f"worst case ${worst:.2f} + ${spent + committed:.2f} committed today is over "
                f"the daily budget ${env.settings.budget_usd_per_day:.2f}"
            )
    if (require_pilot or env.settings.require_pilot) and spec.ceiling_usd > PILOT_USD:
        piloted = [
            r
            for r in rows
            if not r.get("start_failed")
            and float(r.get("est_cost_usd") or 0) <= PILOT_USD
            and (spec.cpu_only or str(r.get("gpu") or "") == spec.gpu_models[0])
        ]
        if not piloted:
            return "require_pilot is on and there is no finished pilot under $1 for this GPU"
    return None
