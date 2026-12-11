from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from typing import Any

from ...kernel.outcome import Outcome
from ...workflows.views import FUNDING

Lines = list[str]


def _receipt(r: Mapping[str, Any]) -> Lines:
    if not r:
        return []
    lines = [
        "receipt",
        f"gpu       {r.get('gpu')}",
        f"provider  {r.get('provider')}",
        f"wall      {r.get('wall_s')}s",
        f"cost      ${float(r.get('cost_usd') or 0):.4f} "
        f"over {len(r.get('attempts') or [])} attempt(s), "
        f"priced at {r.get('block_seconds')} s blocks ({r.get('block_source')})",
        "closed    "
        + ("confirmed by Akash" if r.get("closed_verified") else "NOT confirmed, may still bill"),
        f"paid from {FUNDING.get(str(r.get('funding')), str(r.get('funding')))}",
    ]
    for attempt in r.get("attempts") or []:
        lines.append(
            f"  attempt {attempt['epoch']} {attempt.get('provider') or '-'} {attempt['phase']} "
            f"${float(attempt.get('cost_usd') or 0):.4f} {attempt.get('reason') or ''}".rstrip()
        )
    outputs = r.get("outputs") or []
    lines.append(f"outputs   {len(outputs)}")
    lines += [f"          {p}" for p in outputs]
    if "account_active" in r:
        active = "unknown" if r["account_active"] is None else r["account_active"]
        unconfirmed = int(r.get("ours_unconfirmed") or 0)
        suffix = f", {unconfirmed} unconfirmed" if unconfirmed > 0 else ""
        lines.append(f"account   {active} active, {r.get('ours_open')} ours{suffix}")
    lines.append("Akash's billed amount appears in `barge cost` after a few minutes")
    return lines


def _up(d: Mapping[str, Any]) -> Lines:
    if "sdl" in d:
        return [str(d["sdl"])]
    return [
        f"id       {d.get('id')}",
        f"dseq     {d.get('dseq')}",
        f"provider {d.get('provider')}",
        f"gpu      {d.get('gpu')}",
        f"url      {d.get('url')}",
        f"price    ${float(d.get('usd_hr') or 0):.4f}/h   limit {d.get('hours')}h",
    ]


def _ls(d: Mapping[str, Any]) -> Lines:
    rows = d.get("boxes") or []
    if not rows:
        return ["no open boxes"]
    lines = [f"{'box':16s} {'dseq':16s} {'state':17s} {'gpu':8s} {'price and spend':30s} owner"]
    for row in rows:
        money = (
            f"${row['usd_hr']:.4f}/h ${row['spent_usd']:.4f} so far" if row.get("usd_hr") else ""
        )
        lines.append(
            f"{row['name'] or '-':16s} {row['dseq'] or '-':16s} {row['phase']:17s} "
            f"{row['gpu'] or '':8s} {money:30s} {row['owner']}"
        )
        if row.get("note"):
            lines.append(f"  {row['note']}")
    lines.append(f"\n{d.get('ours_open', 0)} open on this machine")
    return lines


def _jobs(d: Mapping[str, Any]) -> Lines:
    lines: Lines = []
    for box, jobs in (d.get("jobs") or {}).items():
        lines.append(box)
        for name, info in jobs.items():
            state = info.get("state")
            label = f"exit {info.get('exit')}" if state == "exited" else state
            lines.append(f"  {name:<16} {label}")
    for name in d.get("starting_boxes") or []:
        lines.append(f"{name}  still starting")
    if not lines and not (d.get("unreachable_boxes") or []):
        return ["no open boxes"]
    return lines


def _files(d: Mapping[str, Any]) -> Lines:
    lines = [f"{e['size']:>12}  {e['path']}" for e in d.get("entries") or []]
    lines.append(
        f"{d.get('total')} file(s)" + ("; listing truncated" if d.get("truncated") else "")
    )
    return lines


def _cost(d: Mapping[str, Any]) -> Lines:
    if "today_usd" not in d:
        return [
            f"box       {d.get('name')}",
            f"dseq      {d.get('dseq')}",
            f"state     {d.get('state')}",
            f"gpu       {d.get('gpu')}",
            f"price     ${float(d.get('usd_hr') or 0):.4f}/h",
            f"spent     ${float(d.get('spent_usd') or 0):.4f} worst case so far",
            f"limit     {d.get('hours_limit')}h",
            f"restarts  {d.get('restarts')}",
        ]
    lines = [
        f"today      ${d['today_usd']:.4f}",
        f"7 days     ${d['week_usd']:.4f}",
        f"never ran  ${d['never_ready_usd']:.4f}  (boxes that never got ready)",
    ]
    if d.get("account_today_usd") is not None:
        lines.append(
            "Akash says all installs plus Console activity spent "
            f"${d['account_today_usd']:.2f} today, ${d['account_week_usd']:.2f} this week"
        )
    for box in d.get("open") or []:
        lines.append(
            f"open       {box['box']}  {box['phase']}  ${box['usd_hr']:.4f}/h  "
            f"${box['so_far_usd']:.4f} so far"
        )
    for item in (d.get("items") or [])[-15:]:
        paid = item["actual_usd"] if item["actual_usd"] is not None else item["est_usd"]
        tag = "billed" if item["actual_usd"] is not None else "est."
        lines.append(
            f"  {item['day']}  {item['box']!s:16s} {item['kind']:7s} "
            f"${paid:.4f} {tag}  {item['note']}"
        )
    return lines


def _inventory(d: Mapping[str, Any]) -> Lines:
    lines: Lines = []
    models = d.get("models") or []
    if models:
        lines.append(f"{'model':14s} {'vram':8s} {'free':>10s} {'min $/h':>9s} {'avg $/h':>9s}")
        for m in models:
            ram = f"{m['ram_gi']:g}Gi" if m.get("ram_gi") else "-"
            free = f"{m['free']}/{m['total']}"
            lo = f"${m['min_usd_hr']:.3f}" if m.get("min_usd_hr") is not None else "-"
            avg = f"${m['avg_usd_hr']:.3f}" if m.get("avg_usd_hr") is not None else "-"
            lines.append(f"{m['model']!s:14s} {ram:8s} {free:>10s} {lo:>9s} {avg:>9s}")
    else:
        lines.append("no matching GPU models reported")
    provs = d.get("providers") or []
    mf = d.get("max_free") or {}
    if provs:
        lines.append(
            f"\n{len(provs)} online provider(s) with free GPUs; largest free slot: "
            f"{mf.get('gpus', 0)} gpu, {mf.get('cpu', 0)} cpu, {mf.get('mem_gi', 0)}Gi mem, "
            f"{mf.get('disk_gi', 0)}Gi disk, {mf.get('persist_gi', 0)}Gi persist"
        )
    else:
        lines.append("\n0 online providers with free matching GPUs")
    untagged = int(d.get("untagged_or_other_ram_providers") or 0)
    if untagged > 0:
        lines.append(
            f"note: {untagged} additional online provider(s) advertise this GPU without a matching "
            "VRAM tag (ram_gi=null); pass --gpu MODEL without :VRAM to include them"
        )
    return lines


def _quote(d: Mapping[str, Any]) -> Lines:
    lines = []
    for bid in d.get("bids") or []:
        label = str(bid["gpu_model"])
        if bid.get("ram_gi"):
            label += f" {bid['ram_gi']}Gi"
        lines.append(
            f"  bid {bid['provider']}  {label:<14} ~${bid['usd_hr']:.4f}/h"
            + ("  denied" if bid.get("denied") else "")
        )
    return lines


def _wait(d: Mapping[str, Any]) -> Lines:
    lines = [f"job {d.get('job')} {d.get('job_phase')} exit {d.get('job_exit')}"]
    return lines + _receipt(d.get("receipt") or {})


def _run(d: Mapping[str, Any]) -> Lines:
    if "job" not in d:
        code = d.get("job_exit")
        phase = d.get("job_phase")
        if phase is None:
            phase = "failed" if code else "unknown"

        def count(key: str) -> str:
            value = d.get(key)
            return "-" if value is None else str(value)

        line = (
            f"durable run {d.get('box')} {phase} "
            f"exit {code if code is not None else 'unknown'} "
            f"epochs={count('epochs')} failovers={count('failovers')} "
            f"ckpts={count('checkpoints_synced')}"
        )
        return [line, *_receipt(d.get("receipt") or {})]
    return _wait(d)


def _ledger(d: Mapping[str, Any]) -> Lines:
    if "providers" in d:
        lines = [
            f"{'provider':24s} {'boxes':>5s} {'ok':>4s} {'fail':>4s} {'ready_s':>8s} "
            f"{'re/h':>6s} {'$/h':>7s} {'real$/h':>8s}"
        ]
        for s in d["providers"]:
            lines.append(
                f"{s['provider'][:24]:24s} {s['boxes']:5d} {s['started']:4d} "
                f"{s['start_failed']:4d} {s['ready_s_median']:8.1f} "
                f"{s['restart_per_hour']:6.2f} {s['usd_hr_median']:7.3f} {s['real_usd_hr']:8.3f}"
            )
        return lines
    return [
        f"{str(r.get('id'))[:14]:14s} {str(r.get('provider'))[:24]:24s} "
        f"${float(r.get('est_cost_usd') or 0):.4f} {r.get('kind')} {r.get('note') or ''}".rstrip()
        for r in d.get("rows") or []
    ]


def _doctor(d: Mapping[str, Any]) -> Lines:
    if "installation" in d and "source" in d:
        return [f"installation {d['installation']} restored from {d['source']}"]
    line = f"barge {d.get('version')}"
    if d.get("update_available"):
        line += f"  ({d.get('latest_version')} available, run `barge update`)"
    lines = [
        line,
        f"key        {d.get('key_source')}  {'ok' if d.get('key_valid') else 'not ok'}",
        f"network    {'ok' if d.get('network') else 'not ok'}",
        f"install    {d.get('installation')}",
        f"active     {d.get('active')} on the account, {d.get('ours')} tracked",
    ]
    stale = d.get("stale_starts") or []
    if stale:
        lines.append(f"stale      {len(stale)} interrupted start(s) ({', '.join(stale)})")
    if d.get("balance_usd") is not None:
        lines.insert(2, f"balance    ${d['balance_usd']:.2f}")
    if d.get("block_seconds") is not None:
        lines.append(f"blocks     {d['block_seconds']} s ({d.get('block_source')})")
    return lines


def _status(d: Mapping[str, Any]) -> Lines:
    lines = [
        f"box       {d.get('name') or d.get('id') or ''}",
        f"dseq      {d.get('dseq') or ''}",
        f"state     {d.get('state') or ''}",
        f"gpu       {d.get('gpu') or 'cpu'}",
    ]
    if d.get("url"):
        lines.append(f"url       {d['url']}")
    if d.get("usd_hr") is not None:
        lines.append(f"price     ${float(d['usd_hr']):.4f}/h")
    if d.get("spent_usd") is not None:
        lines.append(f"spent     ${float(d['spent_usd']):.4f}")
    if d.get("restarts") is not None:
        lines.append(f"restarts  {d['restarts']}")
    if d.get("chain_now"):
        lines.append(f"chain     {d['chain_now']}")
    elif d.get("chain"):
        lines.append(f"chain     {d['chain']}")
    if d.get("agent"):
        lines.append(f"agent     {d['agent']}")
    if d.get("starter"):
        lines.append(f"starter   {d['starter']}")
    if d.get("active_epoch") is not None:
        lines.append(f"epoch     {d['active_epoch']}")
    if d.get("note"):
        lines.append(f"note      {d['note']}")
    return lines


def _sh(d: Mapping[str, Any]) -> Lines:
    return [str(d.get("out") or "")]


def _job(d: Mapping[str, Any]) -> Lines:
    log = str(d.get("log") or "")
    head = {k: v for k, v in d.items() if k != "log"}
    return [json.dumps(head, indent=1, sort_keys=True, default=str), log]


def _gc(d: Mapping[str, Any]) -> Lines:
    lines = [f"applied: {d.get('applied')}"]
    for key in (
        "closed",
        "would_close",
        "stale_starts",
        "freed_names",
        "unconfirmed",
        "foreign",
        "unknown_owner",
        "errors",
    ):
        items = d.get(key) or []
        if items:
            lines.append(f"{key}: {', '.join(str(x) for x in items)}")
    return lines


def _keyvals(d: Mapping[str, Any]) -> Lines:
    return [f"{k}: {v}" for k, v in sorted(d.items()) if not isinstance(v, (dict, list))]


RENDERERS: Mapping[str, Callable[[Mapping[str, Any]], Lines]] = {
    "inventory": _inventory,
    "up": _up,
    "ls": _ls,
    "jobs": _jobs,
    "files": _files,
    "cost": _cost,
    "quote": _quote,
    "gc": _gc,
    "wait": _wait,
    "run": _run,
    "down": _receipt,
    "receipt": _receipt,
    "ledger": _ledger,
    "doctor": _doctor,
    "status": _status,
    "sh": _sh,
    "job": _job,
    "logs": lambda d: [] if d.get("followed") else [str(d.get("log") or "")],
}


def human(verb: str, outcome: Outcome) -> tuple[Lines, Lines]:
    data = outcome.data
    stdout: Lines = []
    stderr: Lines = []
    if data:
        if data.get("already") and outcome.message:
            stdout.append(outcome.message)
        else:
            stdout = RENDERERS.get(verb, _keyvals)(data)
    elif outcome.message and outcome.ok:
        stdout.append(outcome.message)
    if verb == "jobs":
        for item in data.get("unreachable_boxes") or []:
            reason = item.get("error") or "did not answer, jobs unknown"
            stderr.append(f"{item['box']}: unreachable, {reason}")
    if verb == "sh" and data.get("err"):
        stderr.append(str(data["err"]).rstrip())
    if not outcome.ok:
        stderr.append(f"barge: {outcome.message}")
    if outcome.next_steps:
        stderr.append("next:")
        stderr += [f"  {step}" for step in outcome.next_steps]
    return stdout, stderr
