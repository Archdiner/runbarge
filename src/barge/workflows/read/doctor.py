from __future__ import annotations

from typing import Any

from ...akash.ops import DefinitiveError, retry
from ...kernel.budget import ExecutionBudget
from ...kernel.outcome import DeadlineExceeded, Kind, Outcome, ok
from ...kernel.records import RunRecord
from ...kernel.state import BoxPhase
from ...kernel.version import is_newer
from ...store.liveness import owner_running
from ..env import ReadEnv
from ..pypi import fetch_latest, network_ok


def _is_stale_start(env: ReadEnv, record: RunRecord) -> bool:
    if owner_running(env.root, record.run):
        return False
    non_terminal = [a for a in record.attempts if not a.terminal]
    if not non_terminal:
        return True
    return all(
        a.dseq is None and a.phase in (BoxPhase.INTENT, BoxPhase.CREATING, BoxPhase.CREATE_UNKNOWN)
        for a in non_terminal
    )


def doctor(env: ReadEnv, key_source: str, budget: ExecutionBudget) -> Outcome:
    latest = fetch_latest(env.transport, 3.0)
    data: dict[str, Any] = {
        "version": env.version,
        "latest_version": latest,
        "update_available": bool(latest and is_newer(latest, env.version)),
        "installation": env.installation,
        "state_dir": str(env.root),
        "key_source": key_source,
        "key_valid": False,
        "balance_usd": None,
        "network": network_ok(env.transport),
        "block_seconds": None,
        "block_source": None,
        "active": 0,
        "ours": 0,
        "stale_starts": [],
    }
    steps: list[str] = []
    reader = env.reader()
    try:
        live_boxes = [r for r in reader.live_runs() if r.kind == "box"]
    finally:
        reader.close()
    stale = [r.name for r in live_boxes if _is_stale_start(env, r)]
    live_open = len(live_boxes) - len(stale)
    data["ours"] = len(live_boxes)
    data["stale_starts"] = stale
    if key_source == "missing":
        steps.append("run `barge login` (or set AKASH_API_KEY) to add an Akash Console API key")
    else:
        try:
            console = env.console()
            data["active"] = len(retry(console.active(), budget))
            data["key_valid"] = True
            data["network"] = True
            data["balance_usd"] = retry(console.balance_usd(), budget.within(15))
            block = env.block_time()
            data["block_seconds"] = block.seconds
            data["block_source"] = block.source
        except DefinitiveError as exc:
            if exc.status in (401, 403):
                steps.append(
                    "the key is rejected; create a new key at https://console.akash.network "
                    "and run `barge login`"
                )
            else:
                steps.append(f"the Console API returned {exc.status}: {exc.message}")
        except DeadlineExceeded:
            steps.append("cannot reach https://console-api.akash.network on 443; check the network")
    if not data["network"] and key_source == "missing":
        steps.append("cannot reach https://console-api.akash.network on 443; check the network")
    if data["balance_usd"] is not None and data["balance_usd"] < 1:
        steps.append("balance is low; add a card or top up at https://console.akash.network")
    if live_open:
        steps.append(
            f"{live_open} tracked box(es) still open; run `barge ls` and `barge down NAME`"
        )
    if stale:
        steps.append(
            f"{len(stale)} stale interrupted start(s) ({', '.join(stale)}); "
            "run `barge gc --yes` to prune"
        )
    if data["update_available"]:
        steps.append(f"{latest} is available; run `barge update`")
    healthy = data["key_valid"] and not [s for s in steps if "barge update" not in s]
    if healthy:
        return ok(data, "all checks passed")
    return Outcome(
        Kind.AKASH_REJECTED if not data["key_valid"] else Kind.PARTIAL_INVENTORY,
        data,
        "doctor found problems",
        tuple(steps),
    )
