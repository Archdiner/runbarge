from __future__ import annotations

from typing import Any

from ...akash.clock import utc_day
from ...akash.console import NotFoundOnConsole
from ...akash.ops import DefinitiveError, TransientError, retry
from ...kernel import ledger as ledger_stats
from ...kernel.accounting import worst_case_spend
from ...kernel.budget import ExecutionBudget
from ...kernel.diagnose import market_from_prices, matching_providers, providers_from_api
from ...kernel.ids import BoxName, Dseq
from ...kernel.inventory import CHAIN_MISSING, foreign_rows, local_rows
from ...kernel.outcome import (
    AkashRejected,
    DeadlineExceeded,
    Kind,
    Outcome,
    ok,
)
from ...kernel.presets import status_risk_metrics
from ...kernel.records import RunRecord
from ...kernel.sdl import split_gpu_model
from ...kernel.state import BoxPhase
from ...kernel.tags import Owner, Tag, read_tag
from ...store.files import read_json
from ...store.liveness import owner_running, pid_alive
from ..attach import find
from ..env import ReadEnv
from ..views import box_view, receipt

WEEK_S = 7 * 86400


def _live(env: ReadEnv) -> list[RunRecord]:
    reader = env.reader()
    try:
        return reader.live_runs()
    finally:
        reader.close()


def _chain(env: ReadEnv, which: Dseq, budget: ExecutionBudget) -> str:
    try:
        return retry(env.console().deployment(which), budget).state
    except NotFoundOnConsole:
        return CHAIN_MISSING


def ls(env: ReadEnv, budget: ExecutionBudget) -> Outcome:
    records = [r for r in _live(env) if r.kind == "box"]
    starting = {r.run: owner_running(env.root, r.run) for r in records}
    chain: dict[Dseq, str] = {}
    tags: dict[Dseq, Tag] = {}
    problem = ""
    try:
        console = env.console()
        active = retry(console.active(), budget)
        ours = {r.current.dseq for r in records if r.current is not None and r.current.dseq}
        for record in records:
            cur = record.current
            if cur is not None and cur.dseq:
                chain[cur.dseq] = _chain(env, cur.dseq, budget)
        for item in active:
            if item.dseq not in ours:
                try:
                    tags[item.dseq] = read_tag(
                        retry(console.deployment(item.dseq), budget).sdl, env.installation
                    )
                except NotFoundOnConsole:
                    continue
    except (DeadlineExceeded, DefinitiveError, AkashRejected) as exc:
        problem = f"could not check Akash, showing local records only: {exc}"
    rates = env.rates()
    now = env.clock.now()
    rows = local_rows(records, chain, starting, rates, now)
    mine = {Dseq(r.dseq) for r in rows if r.dseq}
    rows += foreign_rows(tags, mine)
    data = {
        "boxes": [r.to_dict() for r in rows],
        "ours_open": sum(1 for r in rows if r.name),
        "untracked_active_dseq": [r.dseq for r in rows if not r.name],
        "this_install_untracked": [
            which for which, tag in tags.items() if tag.owner is Owner.THIS_INSTALL
        ],
    }
    if problem:
        return Outcome(Kind.PARTIAL_INVENTORY, data, problem, ("barge doctor",))
    return ok(data)


def status(env: ReadEnv, name: BoxName, budget: ExecutionBudget) -> Outcome:
    record = find(env, name)
    now = env.clock.now()
    view = box_view(record, env.rates(), now)
    steps: list[str] = []
    cur = record.current
    active_epoch = cur.epoch if cur is not None else 0
    ckpt_meta = read_json(env.root / "checkpoints" / name / "latest.json")
    last_ckpt_at: float | None = None
    if isinstance(ckpt_meta, dict) and ckpt_meta.get("created_at") is not None:
        last_ckpt_at = float(ckpt_meta["created_at"])
    view.update(
        status_risk_metrics(
            active_epoch=active_epoch,
            spent_usd=float(view.get("spent_usd") or 0.0),
            now=now,
            last_checkpoint_at=last_ckpt_at,
            sync_interval_s=300.0,
        )
    )
    if record.ended is None and cur is not None and cur.phase is not BoxPhase.READY:
        alive = owner_running(env.root, record.run) or (
            cur.phase is not BoxPhase.INTENT and pid_alive(record.owner)
        )
        view["process_alive"] = alive
        steps.append(
            f"barge down {name} stops it now"
            if alive
            else f"the starter is gone; barge down {name} closes it and frees the name"
        )
    if record.ended is None and cur is not None and cur.dseq:
        try:
            view["chain_now"] = _chain(env, cur.dseq, budget.within(30))
        except (DeadlineExceeded, TransientError) as exc:
            view["chain_now"] = "unreachable"
            return Outcome(
                Kind.PARTIAL_INVENTORY,
                view,
                f"could not check Akash, showing local status only: {exc}",
                ("barge doctor",),
            )
    if record.ended is None and cur is not None and cur.phase is BoxPhase.READY:
        health = env.box(cur.url, cur.token).probe(15)
        view["agent"] = "answering" if health is not None else "not answering"
        if health is not None and health.boot_id != cur.boot_id:
            view["restarted_since_last_check"] = True
    return Outcome(Kind.OK, view, next_steps=tuple(steps))


def cost(env: ReadEnv, name: BoxName | None, budget: ExecutionBudget) -> Outcome:
    rates = env.rates()
    now = env.clock.now()
    if name is not None:
        record = find(env, name)
        view = box_view(record, rates, now)
        view["hours_limit"] = record.spec.hours
        view["budget_usd"] = record.spec.budget_usd
        view["note"] = "worst case: unconfirmed closes count until their runtime limit"
        return ok(view)
    reader = env.reader()
    try:
        rows = reader.ledger()
        recent = reader.runs_since(now - WEEK_S)
    finally:
        reader.close()
    open_boxes = [
        {
            "box": r.name,
            "phase": r.current.phase.value if r.current else "intent",
            "usd_hr": round(rates.usd_hr(r.current.uact), 6) if r.current else 0.0,
            "so_far_usd": round(worst_case_spend(r.cost(), rates, now), 6),
        }
        for r in recent
        if r.ended is None and r.kind == "box"
    ]
    actual: dict[str, float] = {}
    days: dict[str, float] = {}
    note = ""
    try:
        spend = retry(env.console().spend(utc_day(now - WEEK_S), utc_day(now + 86400)), budget)
        actual, days = dict(spend.by_dseq), dict(spend.by_day)
    except (DeadlineExceeded, DefinitiveError) as exc:
        note = f"could not read Akash spend, showing estimates: {exc}"
    summary = ledger_stats.spend_summary(rows, open_boxes, now, actual, days)
    summary["block_seconds"] = rates.block.seconds
    summary["block_source"] = rates.block.source
    if note:
        return Outcome(Kind.PARTIAL_INVENTORY, summary, note)
    return ok(summary)


def receipt_of(env: ReadEnv, name: BoxName, budget: ExecutionBudget) -> Outcome:
    record = find(env, name)
    try:
        funding = retry(env.console().funding(), budget.within(15))
    except (DeadlineExceeded, DefinitiveError):
        funding = "unknown"
    return ok(receipt(record, env.rates(), env.clock.now(), funding, []))


def ledger(env: ReadEnv, providers: bool) -> Outcome:
    reader = env.reader()
    try:
        rows = reader.ledger()
    finally:
        reader.close()
    if providers:
        return ok({"providers": ledger_stats.provider_stats(rows)})
    return ok({"rows": rows})


def canary(env: ReadEnv, budget: ExecutionBudget) -> Outcome:
    console = env.console()
    try:
        active = retry(console.active(), budget)
    except (DeadlineExceeded, TransientError) as exc:
        raise AkashRejected(
            f"could not reach Akash Console for canary: {exc}", ["barge doctor"]
        ) from None
    reader = env.reader()
    try:
        runs = reader.runs_since(env.clock.now() - WEEK_S)
    finally:
        reader.close()
    expected: dict[Dseq, RunRecord] = {}
    closed: dict[Dseq, RunRecord] = {}
    for record in runs:
        for attempt in record.attempts:
            if attempt.dseq is None:
                continue
            if attempt.phase in (BoxPhase.CLOSED, BoxPhase.ABANDONED):
                closed[attempt.dseq] = record
            elif record.ended is None:
                expected[attempt.dseq] = record
    matched_ours = 0
    unexpected: list[dict[str, Any]] = []
    still_billing: list[dict[str, Any]] = []
    for item in active:
        if item.dseq in expected:
            matched_ours += 1
            continue
        if item.dseq in closed:
            still_billing.append({"dseq": item.dseq, "box": closed[item.dseq].name})
            continue
        try:
            tag = read_tag(retry(console.deployment(item.dseq), budget).sdl, env.installation)
            owner = tag.owner.value
        except NotFoundOnConsole:
            owner = "unknown"
        unexpected.append({"dseq": item.dseq, "provider": item.provider, "owner": owner})
    try:
        balance: float | None = retry(console.balance_usd(), budget.within(15))
    except (DeadlineExceeded, DefinitiveError):
        balance = None
    data = {
        "active": len(active),
        "ours": matched_ours,
        "ours_unconfirmed": len(expected) - matched_ours,
        "unexpected": unexpected,
        "closed_but_active": still_billing,
        "balance_usd": balance,
    }
    if unexpected or still_billing:
        return Outcome(
            Kind.UNEXPECTED_SPEND,
            data,
            f"{len(unexpected)} unexpected active deployment(s), {len(still_billing)} closed "
            "locally but still active on Akash",
            ("barge ls", "barge gc --yes"),
        )
    return ok(data, f"{len(active)} active, all expected")


def inventory(
    env: ReadEnv,
    gpu_models: tuple[str, ...],
    max_usd_hr: float | None,
    budget: ExecutionBudget,
) -> Outcome:
    import math

    console = env.console()
    try:
        raw_prices = retry(console.gpu_prices(), budget.within(30))
        raw_providers = retry(console.providers(), budget.within(30))
    except (DeadlineExceeded, DefinitiveError, TransientError) as exc:
        raise AkashRejected(
            f"could not fetch live Akash inventory: {exc}", ["barge doctor"]
        ) from None
    market = market_from_prices(raw_prices)
    provs = providers_from_api(raw_providers)
    wanted_bases = {split_gpu_model(m.lower())[0] for m in gpu_models if m != "any"}
    model_rows: list[dict[str, Any]] = []
    for name in sorted(market):
        if wanted_bases and name not in wanted_bases:
            continue
        info = market[name]
        for v in sorted(info.variants, key=lambda x: (x.ram_gi, x.min_usd_hr)):
            if max_usd_hr is not None and math.isfinite(v.min_usd_hr) and v.min_usd_hr > max_usd_hr:
                continue
            model_rows.append(
                {
                    "model": name,
                    "ram_gi": None if v.ram_gi <= 0 else round(v.ram_gi, 1),
                    "free": v.free,
                    "total": v.total,
                    "min_usd_hr": round(v.min_usd_hr, 4) if math.isfinite(v.min_usd_hr) else None,
                    "avg_usd_hr": round(v.avg_usd_hr, 4) if math.isfinite(v.avg_usd_hr) else None,
                }
            )
    matched = matching_providers(
        provs,
        gpu_models,
        deny=set(env.settings.deny_providers),
        require_free_gpus=1,
        strict_ram=True,
    )
    untagged_matched = matching_providers(
        provs,
        gpu_models,
        deny=set(env.settings.deny_providers),
        require_free_gpus=1,
        strict_ram=False,
    )
    max_free = {
        "gpus": max((p.free_gpus for p in matched), default=0),
        "cpu": round(max((p.free_cpu for p in matched), default=0.0), 1),
        "mem_gi": round(max((p.free_mem_gi for p in matched), default=0.0), 1),
        "disk_gi": round(max((p.free_disk_gi for p in matched), default=0.0), 1),
        "persist_gi": round(max((p.free_persist_gi for p in matched), default=0.0), 1),
    }
    data: dict[str, Any] = {
        "models": model_rows,
        "providers": [p.to_dict() for p in matched],
        "untagged_or_other_ram_providers": len(untagged_matched) - len(matched),
        "max_free": max_free,
    }
    return ok(
        data,
        f"{len(model_rows)} GPU variant(s), {len(matched)} online provider(s) with free GPUs",
    )
