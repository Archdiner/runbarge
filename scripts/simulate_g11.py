from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import os
import random
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace

from barge.kernel.accounting import (
    SECONDS_PER_HOUR,
    AttemptCost,
    BlockTime,
    Rates,
    RunCost,
    remaining_budget,
    runtime_hours_for_attempt,
    worst_case_spend,
)
from barge.kernel.checkpoint import (
    CheckpointFile,
    CheckpointManifest,
    can_accept_manifest,
    select_latest_manifest,
)
from barge.kernel.failover import (
    MIN_FAILOVER_RUNTIME_S,
    FailureClass,
    classify_failure,
    decide_failover,
    fenced_epoch_valid,
)
from barge.kernel.outcome import InvalidInput, Kind
from barge.kernel.state import BoxPhase


def _sha256_tag(tag: str) -> str:
    return hashlib.sha256(tag.encode("utf-8")).hexdigest()


def _make_manifest(
    run_id: str,
    epoch: int,
    step: int,
    created_at: float,
    tag: str,
) -> CheckpointManifest:
    entry = CheckpointFile(
        rel_path="weights.bin",
        size=1024 + step * 16,
        sha256=_sha256_tag(f"{run_id}:{epoch}:{step}:{tag}"),
    )
    return CheckpointManifest(
        run_id=run_id,
        epoch=epoch,
        step=step,
        created_at=created_at,
        files=(entry,),
    )


def _inject_mid_sync_corrupt_manifest(
    rng: random.Random, run_id: str, epoch: int, step: int, now: float
) -> None:
    """Exercise corrupt/truncated manifests during mid-sync cuts; must fail cleanly."""
    mode = rng.randrange(5)
    if mode == 0:
        try:
            json.loads('{"run_id": "truncated", "step": ')
        except json.JSONDecodeError:
            return
        raise AssertionError("truncated JSON unexpectedly parsed")

    bad_payloads: list[dict[str, object]] = [
        {"run_id": run_id, "epoch": epoch, "created_at": now, "files": []},
        {"run_id": run_id, "epoch": -1, "step": step, "created_at": now, "files": []},
        {
            "run_id": run_id,
            "epoch": epoch,
            "step": step,
            "created_at": now,
            "files": [{"rel_path": "weights.bin", "size": 64, "sha256": "deadbeef"}],
        },
        {
            "run_id": run_id,
            "epoch": epoch,
            "step": step,
            "created_at": now,
            "files": [
                {
                    "rel_path": "../escape.bin",
                    "size": 64,
                    "sha256": _sha256_tag("escape"),
                }
            ],
        },
    ]
    payload = bad_payloads[mode - 1]
    try:
        CheckpointManifest.from_dict(payload)
    except InvalidInput:
        return
    raise AssertionError(f"corrupt manifest unexpectedly accepted: {payload!r}")


def _exercise_zombie_writes(
    rng: random.Random,
    run_id: str,
    active_epoch: int,
    ckpt_epoch: int,
    ckpt_step: int,
    zombie_epochs: list[int],
    accepted: list[CheckpointManifest],
    now: float,
) -> None:
    """Verify stale zombie epochs are always fenced out without corrupting checkpoints."""
    if not zombie_epochs:
        return
    latest_before = select_latest_manifest(accepted)
    for ze in zombie_epochs:
        for cand_step in (max(0, ckpt_step), ckpt_step + rng.randint(1, 50)):
            zombie_manifest = _make_manifest(run_id, ze, cand_step, now, "zombie")
            assert not fenced_epoch_valid(active_epoch, zombie_manifest.epoch), (
                active_epoch,
                zombie_manifest,
            )
            if ckpt_epoch == active_epoch:
                assert not can_accept_manifest(ckpt_epoch, ckpt_step, zombie_manifest), (
                    ckpt_epoch,
                    ckpt_step,
                    zombie_manifest,
                )
    assert select_latest_manifest(accepted) == latest_before


def run_g11_seed(seed: int) -> None:
    rng = random.Random(seed)
    run_id = f"inst:g11-seed-{seed}"
    scenario = seed % 5

    block_s = rng.choice([2.0, 6.0, 10.0])
    rates = Rates(block=BlockTime(seconds=block_s, source="g11-chaos"))
    max_usd_hr = rng.choice([0.50, 1.0, 2.0])
    hours = rng.choice([0.5, 1.0, 2.0])
    if scenario == 1:
        budget_usd = round(max_usd_hr * rng.uniform(0.35, 0.85), 4)
    else:
        budget_usd = round(max_usd_hr * rng.uniform(0.60, 3.0), 4)

    max_epochs = rng.randint(2, 6)
    target_steps = rng.randint(2, 10)
    sync_interval_s = rng.choice([30.0, 60.0, 120.0])

    t0 = 1_800_000_000.0
    now = t0
    deadline = t0 + hours * SECONDS_PER_HOUR

    attempts: list[AttemptCost] = []
    accepted: list[CheckpointManifest] = []
    zombie_epochs: list[int] = []

    active_epoch = 0
    ckpt_epoch = 0
    ckpt_step = 0
    live_step = 0
    work_lost_intervals = 0
    provider_failures = 0
    failovers = 0
    user_failed = False

    ceiling = rates.uact_ceiling(max_usd_hr)
    min_uact = max(1, int(ceiling * 0.6))

    while True:
        run_before = RunCost(
            attempts=tuple(attempts),
            budget_usd=budget_usd,
            max_usd_hr=max_usd_hr,
        )
        hours_left = max(0.0, (deadline - now) / SECONDS_PER_HOUR)
        alloc_hours = runtime_hours_for_attempt(run_before, rates, now, hours_left)
        if alloc_hours * SECONDS_PER_HOUR < MIN_FAILOVER_RUNTIME_S:
            break

        uact = float(rng.randint(min_uact, ceiling))
        assert rates.usd_hr(uact) <= max_usd_hr + 1e-9

        attempt_deadline = min(deadline, now + alloc_hours * SECONDS_PER_HOUR)
        attempt = AttemptCost(
            epoch=active_epoch,
            phase=BoxPhase.READY,
            uact_per_block=uact,
            leased_at=now,
            closed_at=None,
            runtime_deadline=attempt_deadline,
        )
        attempts.append(attempt)

        # Even at the worst-case deadline of this attempt, total spend stays under budget.
        worst_run = RunCost(
            attempts=tuple(attempts),
            budget_usd=budget_usd,
            max_usd_hr=max_usd_hr,
        )
        assert worst_case_spend(worst_run, rates, attempt_deadline) <= budget_usd + 1e-9

        halted = False
        completed = False

        while True:
            _exercise_zombie_writes(
                rng,
                run_id,
                active_epoch,
                ckpt_epoch,
                ckpt_step,
                zombie_epochs,
                accepted,
                now,
            )

            if now >= attempt_deadline - 1.0:
                # Deadline or budget cap reached on this provider attempt.
                attempts[-1] = replace(attempt, phase=BoxPhase.CLOSED, closed_at=attempt_deadline)
                now = attempt_deadline
                halted = True
                break

            step_dt = min(sync_interval_s, max(1.0, (attempt_deadline - now) * 0.5))
            now += step_dt
            live_step = ckpt_step + 1

            if scenario == 3 or rng.random() < 0.25:
                _inject_mid_sync_corrupt_manifest(rng, run_id, active_epoch, live_step, now)

            if scenario == 2 and active_epoch == 0 and (ckpt_step >= 1 or rng.random() < 0.5):
                fc = classify_failure(Kind.JOB_FAILED, job_exit=rng.randint(1, 255))
                assert fc is FailureClass.USER_CODE_FAILURE
                attempts[-1] = replace(attempt, phase=BoxPhase.CLOSED, closed_at=now)
                run_now = RunCost(
                    attempts=tuple(attempts),
                    budget_usd=budget_usd,
                    max_usd_hr=max_usd_hr,
                )
                dec = decide_failover(run_now, rates, now, deadline, fc, active_epoch, max_epochs)
                assert not dec.should_failover
                assert dec.next_epoch is None
                assert failovers == 0
                user_failed = True
                halted = True
                break

            # Randomly choose whether provider dies mid-interval before flushing checkpoint.
            die_before_sync = rng.random() < (0.55 if scenario in (0, 1) else 0.25)
            if not die_before_sync:
                manifest = _make_manifest(run_id, active_epoch, live_step, now, "sync")
                assert fenced_epoch_valid(active_epoch, manifest.epoch)
                assert can_accept_manifest(ckpt_epoch, ckpt_step, manifest)
                accepted.append(manifest)
                ckpt_epoch = manifest.epoch
                ckpt_step = manifest.step
                assert select_latest_manifest(accepted) == manifest

                if ckpt_step >= target_steps:
                    attempts[-1] = replace(attempt, phase=BoxPhase.CLOSED, closed_at=now)
                    completed = True
                    break

            # Trigger either user failure (post-failover) or provider death.
            if rng.random() < 0.08 and scenario != 1:
                fc = classify_failure(Kind.JOB_FAILED, job_exit=rng.randint(1, 255))
                assert fc is FailureClass.USER_CODE_FAILURE
                attempts[-1] = replace(attempt, phase=BoxPhase.CLOSED, closed_at=now)
                run_now = RunCost(
                    attempts=tuple(attempts),
                    budget_usd=budget_usd,
                    max_usd_hr=max_usd_hr,
                )
                dec = decide_failover(run_now, rates, now, deadline, fc, active_epoch, max_epochs)
                assert not dec.should_failover
                assert dec.next_epoch is None
                user_failed = True
                halted = True
                break

            if die_before_sync or rng.random() < 0.35:
                lost_here = live_step - ckpt_step
                assert 0 <= lost_here <= 1
                work_lost_intervals += lost_here
                provider_failures += 1
                live_step = ckpt_step

                become_zombie = (scenario == 1 and active_epoch == 0) or rng.random() < 0.5
                if become_zombie:
                    attempts[-1] = replace(
                        attempt, phase=BoxPhase.CLOSE_UNCONFIRMED, closed_at=None
                    )
                    zombie_epochs.append(active_epoch)
                else:
                    attempts[-1] = replace(attempt, phase=BoxPhase.CLOSED, closed_at=now)

                run_now = RunCost(
                    attempts=tuple(attempts),
                    budget_usd=budget_usd,
                    max_usd_hr=max_usd_hr,
                )
                assert worst_case_spend(run_now, rates, now) <= budget_usd + 1e-9

                death_kind = rng.choice([Kind.JOB_LOST, Kind.BOX_UNREACHABLE, Kind.START_FAILED])
                fc = classify_failure(death_kind)
                assert fc is FailureClass.PROVIDER_DEATH

                dec = decide_failover(run_now, rates, now, deadline, fc, active_epoch, max_epochs)
                if not dec.should_failover:
                    assert dec.next_epoch is None
                    assert (
                        active_epoch + 1 >= max_epochs
                        or dec.runtime_hours * SECONDS_PER_HOUR < MIN_FAILOVER_RUNTIME_S
                    )
                    halted = True
                    break

                assert dec.next_epoch == active_epoch + 1
                assert (
                    worst_case_spend(run_now, rates, now) + dec.runtime_hours * max_usd_hr
                    <= budget_usd + 1e-9
                )
                active_epoch = dec.next_epoch
                failovers += 1
                break

        if completed or halted:
            break

    # Final zombie attack after run stops (all epochs <= active_epoch are fenced out).
    _exercise_zombie_writes(
        rng,
        run_id,
        active_epoch + 1,
        ckpt_epoch,
        ckpt_step,
        zombie_epochs,
        accepted,
        now,
    )

    final_run = RunCost(attempts=tuple(attempts), budget_usd=budget_usd, max_usd_hr=max_usd_hr)
    final_spend = worst_case_spend(final_run, rates, now)
    left = remaining_budget(final_run, rates, now)
    assert final_spend <= budget_usd + 1e-9, (seed, final_spend, budget_usd)
    assert left is not None and left >= -1e-9, (seed, left)
    assert work_lost_intervals <= provider_failures, (seed, work_lost_intervals, provider_failures)
    assert ckpt_epoch <= active_epoch, (seed, ckpt_epoch, active_epoch)
    if scenario == 2 and user_failed and active_epoch == 0:
        assert failovers == 0

    for prev, curr in itertools.pairwise(accepted):
        assert (prev.epoch, prev.step) < (curr.epoch, curr.step), (seed, prev, curr)
        assert prev.epoch <= curr.epoch, (seed, prev, curr)
    if accepted:
        latest = select_latest_manifest(accepted)
        assert latest is not None
        assert (latest.epoch, latest.step) == (ckpt_epoch, ckpt_step)


def _run_shard(seeds: list[int]) -> None:
    for seed in seeds:
        run_g11_seed(seed)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--seeds", type=int, default=5000)
    args = parser.parse_args()
    workers = min(8, os.cpu_count() or 1)
    seeds = list(range(args.seeds))
    shards = [seeds[i::workers] for i in range(workers)]
    with ProcessPoolExecutor(max_workers=workers) as pool:
        list(pool.map(_run_shard, shards))
    print(f"{args.seeds} G11 chaos seeds ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
