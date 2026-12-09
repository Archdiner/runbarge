from __future__ import annotations

import hashlib
import itertools
import json
import os
import shutil
import subprocess
import sys
from collections import deque
from dataclasses import dataclass, replace
from pathlib import Path

from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule,
    run_state_machine_as_test,
)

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

ROOT = Path(__file__).resolve().parents[1]

# Exact integer-second pricing for BFS:
# BlockTime = 1.0s, max_usd_hr = 3.60 -> uact_ceiling = 1000 -> 1 cent = 10 seconds.
# MIN_FAILOVER_RUNTIME_S (120s) = 12 cents exact.
BFS_RATES = Rates(block=BlockTime(seconds=1.0, source="bfs"))
BFS_MAX_USD_HR = 3.60
BFS_UACT = float(BFS_RATES.uact_ceiling(BFS_MAX_USD_HR))
BFS_MAX_EPOCHS = 3
BFS_MAX_STEP = 3
BFS_INITIAL_BUDGET_CENTS = 100
BFS_EPOCH_MAX_CENTS = 40
BFS_CONFIRMED_COSTS = (10, 40)


def _sha256_tag(tag: str) -> str:
    return hashlib.sha256(tag.encode("utf-8")).hexdigest()


def _make_manifest(
    run_id: str,
    epoch: int,
    step: int,
    created_at: float,
    tag: str,
) -> CheckpointManifest:
    return CheckpointManifest(
        run_id=run_id,
        epoch=epoch,
        step=step,
        created_at=created_at,
        files=(
            CheckpointFile(
                rel_path="weights.bin",
                size=1024 + step,
                sha256=_sha256_tag(f"{run_id}:{epoch}:{step}:{tag}"),
            ),
        ),
    )


@dataclass(frozen=True)
class G11BfsState:
    active_epoch: int
    ckpt_epoch: int
    ckpt_step: int
    budget_cents: int
    reserved_cents: int
    zombie_mask: int
    live_step: int
    done: bool
    job_succeeded: bool
    success_epoch: int

    def core_tuple(self) -> tuple[int, int, int, int, int, int, int, int]:
        return (
            self.active_epoch,
            self.ckpt_epoch,
            self.ckpt_step,
            self.budget_cents,
            self.reserved_cents,
            self.zombie_mask,
            int(self.job_succeeded),
            self.success_epoch,
        )


def _bfs_run_cost(spent_cents: int, reserved_cents: int) -> RunCost:
    attempts: list[AttemptCost] = []
    if spent_cents > 0:
        attempts.append(
            AttemptCost(
                epoch=0,
                phase=BoxPhase.CLOSED,
                uact_per_block=BFS_UACT,
                leased_at=0.0,
                closed_at=float(spent_cents * 10),
                runtime_deadline=float(spent_cents * 10),
            )
        )
    if reserved_cents > 0:
        attempts.append(
            AttemptCost(
                epoch=1,
                phase=BoxPhase.CLOSE_UNCONFIRMED,
                uact_per_block=BFS_UACT,
                leased_at=0.0,
                closed_at=None,
                runtime_deadline=float(reserved_cents * 10),
            )
        )
    return RunCost(
        attempts=tuple(attempts),
        budget_usd=BFS_INITIAL_BUDGET_CENTS / 100.0,
        max_usd_hr=BFS_MAX_USD_HR,
    )


def _explore_g11_bfs() -> tuple[frozenset[G11BfsState], int]:
    start = G11BfsState(
        active_epoch=0,
        ckpt_epoch=0,
        ckpt_step=0,
        budget_cents=BFS_INITIAL_BUDGET_CENTS,
        reserved_cents=0,
        zombie_mask=0,
        live_step=0,
        done=False,
        job_succeeded=False,
        success_epoch=0,
    )
    seen: set[G11BfsState] = {start}
    queue: deque[G11BfsState] = deque([start])
    edges = 0
    now = 1_800_000_000.0
    deadline = now + 3600.0

    def push(nxt: G11BfsState) -> None:
        nonlocal edges
        edges += 1
        if nxt not in seen:
            seen.add(nxt)
            queue.append(nxt)

    while queue:
        s = queue.popleft()
        spent_cents = BFS_INITIAL_BUDGET_CENTS - s.budget_cents
        available_cents = s.budget_cents - s.reserved_cents
        epoch_alloc_cents = min(BFS_EPOCH_MAX_CENTS, available_cents)

        # Invariants checked on every reachable state:
        # 1. NoSplitBrain: checkpoint epoch never leads active_epoch and no zombie bit >= active
        assert s.ckpt_epoch <= s.active_epoch, s
        if s.done:
            assert (s.zombie_mask >> (s.active_epoch + 1)) == 0, s
        else:
            assert (s.zombie_mask >> s.active_epoch) == 0, s

        # 2. BudgetCapRespected: spent + reserved <= initial budget
        assert spent_cents + s.reserved_cents <= BFS_INITIAL_BUDGET_CENTS, s
        assert s.budget_cents >= s.reserved_cents, s

        # 3. BoundedWorkLoss: at most 1 sync interval ahead of durable checkpoint
        assert 0 <= s.live_step - s.ckpt_step <= 1, s

        # 4. NoPostSuccessFailover: a succeeded job never advances the epoch
        assert (not s.job_succeeded) or s.active_epoch == s.success_epoch, s

        # Check zombie write attempts from every recorded zombie epoch (< active_epoch).
        for ze in range(BFS_MAX_EPOCHS):
            if not (s.zombie_mask & (1 << ze)):
                continue
            fenced_target = s.active_epoch + 1 if s.done else s.active_epoch
            for cand_step in (s.ckpt_step, s.ckpt_step + 1):
                zm = _make_manifest("bfs", ze, cand_step, now, "zombie")
                assert not fenced_epoch_valid(fenced_target, zm.epoch), (s, zm)
                if s.ckpt_epoch == s.active_epoch and not s.done:
                    assert not can_accept_manifest(s.ckpt_epoch, s.ckpt_step, zm), (s, zm)

        if s.done or s.job_succeeded:
            continue

        # Transition 1: DoWork (advance 1 sync interval)
        if s.live_step == s.ckpt_step and s.live_step < BFS_MAX_STEP:
            push(replace(s, live_step=s.live_step + 1))

        # Transition 2: WriteCkpt(active_epoch)
        if s.live_step > s.ckpt_step:
            cand = _make_manifest("bfs", s.active_epoch, s.live_step, now, "ckpt")
            assert fenced_epoch_valid(s.active_epoch, cand.epoch), (s, cand)
            assert can_accept_manifest(s.ckpt_epoch, s.ckpt_step, cand), (s, cand)
            push(replace(s, ckpt_epoch=s.active_epoch, ckpt_step=s.live_step))

        # Transition 3: UserCodeFailure -> must fail fast with 0 failovers
        for raw_cost in BFS_CONFIRMED_COSTS:
            cost_cents = min(raw_cost, epoch_alloc_cents)
            new_spent = spent_cents + cost_cents
            new_budget = s.budget_cents - cost_cents
            run = _bfs_run_cost(new_spent, s.reserved_cents)
            assert worst_case_spend(run, BFS_RATES, now) <= BFS_INITIAL_BUDGET_CENTS / 100.0 + 1e-9
            fc = classify_failure(Kind.JOB_FAILED, job_exit=7)
            assert fc is FailureClass.USER_CODE_FAILURE
            dec = decide_failover(run, BFS_RATES, now, deadline, fc, s.active_epoch, BFS_MAX_EPOCHS)
            assert not dec.should_failover, (s, dec)
            assert dec.next_epoch is None, (s, dec)
            push(replace(s, budget_cents=new_budget, live_step=s.ckpt_step, done=True))

        # Transition 4: ProviderFailCloseConfirmed
        for raw_cost in BFS_CONFIRMED_COSTS:
            cost_cents = min(raw_cost, epoch_alloc_cents)
            new_spent = spent_cents + cost_cents
            new_budget = s.budget_cents - cost_cents
            run = _bfs_run_cost(new_spent, s.reserved_cents)
            assert worst_case_spend(run, BFS_RATES, now) <= BFS_INITIAL_BUDGET_CENTS / 100.0 + 1e-9
            fc = classify_failure(Kind.JOB_LOST)
            assert fc is FailureClass.PROVIDER_DEATH
            dec = decide_failover(run, BFS_RATES, now, deadline, fc, s.active_epoch, BFS_MAX_EPOCHS)
            if dec.should_failover:
                assert dec.next_epoch == s.active_epoch + 1
                assert (
                    worst_case_spend(run, BFS_RATES, now) + dec.runtime_hours * BFS_MAX_USD_HR
                    <= BFS_INITIAL_BUDGET_CENTS / 100.0 + 1e-9
                )
                push(
                    replace(
                        s,
                        active_epoch=dec.next_epoch,
                        budget_cents=new_budget,
                        live_step=s.ckpt_step,
                        done=False,
                    )
                )
            else:
                push(replace(s, budget_cents=new_budget, live_step=s.ckpt_step, done=True))

        # Transition 5: ProviderFailZombieUnconfirmed
        new_reserved = s.reserved_cents + epoch_alloc_cents
        new_zombie_mask = s.zombie_mask | (1 << s.active_epoch)
        run_z = _bfs_run_cost(spent_cents, new_reserved)
        assert worst_case_spend(run_z, BFS_RATES, now) <= BFS_INITIAL_BUDGET_CENTS / 100.0 + 1e-9
        fc_z = classify_failure(Kind.BOX_UNREACHABLE)
        assert fc_z is FailureClass.PROVIDER_DEATH
        dec_z = decide_failover(
            run_z, BFS_RATES, now, deadline, fc_z, s.active_epoch, BFS_MAX_EPOCHS
        )
        if dec_z.should_failover:
            assert dec_z.next_epoch == s.active_epoch + 1
            assert (
                worst_case_spend(run_z, BFS_RATES, now) + dec_z.runtime_hours * BFS_MAX_USD_HR
                <= BFS_INITIAL_BUDGET_CENTS / 100.0 + 1e-9
            )
            push(
                replace(
                    s,
                    active_epoch=dec_z.next_epoch,
                    reserved_cents=new_reserved,
                    zombie_mask=new_zombie_mask,
                    live_step=s.ckpt_step,
                    done=False,
                )
            )
        else:
            push(
                replace(
                    s,
                    reserved_cents=new_reserved,
                    zombie_mask=new_zombie_mask,
                    live_step=s.ckpt_step,
                    done=True,
                )
            )

        # Transition 6: Complete
        if s.live_step == s.ckpt_step:
            for raw_cost in BFS_CONFIRMED_COSTS:
                cost_cents = min(raw_cost, epoch_alloc_cents)
                new_budget = s.budget_cents - cost_cents
                push(replace(s, budget_cents=new_budget, done=True))

        # Transition 7: JobSucceededCloseUnconfirmed. The job exited zero but the
        # close is unconfirmed; record the success epoch and allow no failover.
        if s.live_step == s.ckpt_step:
            for raw_cost in BFS_CONFIRMED_COSTS:
                cost_cents = min(raw_cost, epoch_alloc_cents)
                if cost_cents > s.budget_cents - s.reserved_cents:
                    continue
                push(
                    replace(
                        s,
                        budget_cents=s.budget_cents - cost_cents,
                        live_step=s.ckpt_step,
                        job_succeeded=True,
                        success_epoch=s.active_epoch,
                    )
                )

    return frozenset(seen), edges


BFS_STATES, BFS_EDGES = _explore_g11_bfs()


def test_g11_bfs_exhaustive() -> None:
    assert len(BFS_STATES) > 100
    assert len(BFS_STATES) < BFS_EDGES
    core_tuples = {s.core_tuple() for s in BFS_STATES}
    assert len(core_tuples) > 50
    assert any(s.active_epoch == BFS_MAX_EPOCHS - 1 for s in BFS_STATES)
    assert any(s.reserved_cents > 0 and s.done for s in BFS_STATES)
    assert any(s.ckpt_step == BFS_MAX_STEP for s in BFS_STATES)
    assert any(s.job_succeeded for s in BFS_STATES)


def test_g11_post_success_close_unconfirmed_never_fails_over() -> None:
    spec = (ROOT / "spec" / "BargeG11.tla").read_text(encoding="utf-8")
    assert "JobSucceededCloseUnconfirmed" in spec
    assert "NoPostSuccessFailover" in spec
    cfg = (ROOT / "spec" / "BargeG11.cfg").read_text(encoding="utf-8")
    assert "NoPostSuccessFailover" in cfg

    succeeded = [state for state in BFS_STATES if state.job_succeeded]
    assert succeeded
    for state in succeeded:
        assert state.active_epoch == state.success_epoch

    now = 1_800_000_000.0
    fc = classify_failure(Kind.CLOSE_UNCONFIRMED)
    assert fc is not FailureClass.PROVIDER_DEATH
    run = _bfs_run_cost(BFS_CONFIRMED_COSTS[0], 0)
    dec = decide_failover(run, BFS_RATES, now, now + 3600.0, fc, 0, BFS_MAX_EPOCHS)
    assert not dec.should_failover
    assert dec.next_epoch is None


def test_g11_tlc_passes_and_broken_fails(tmp_path: Path) -> None:
    spec = ROOT / "spec"
    names = ("BargeG11.tla", "BargeG11.cfg", "BargeG11Broken.tla", "BargeG11Broken.cfg")
    for name in names:
        path = spec / name
        assert path.is_file(), f"missing spec file: {path}"
        assert path.stat().st_size > 0, f"empty spec file: {path}"

    jar = next(
        (
            candidate
            for candidate in (Path("/tmp/tla2tools.jar"), spec / "tla2tools.jar")
            if candidate.is_file()
        ),
        None,
    )
    java = shutil.which("java")
    if jar is None or java is None:
        return

    work = tmp_path / "tlc"
    work.mkdir()
    for name in names:
        shutil.copy2(spec / name, work / name)

    def run(module: str, config: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                str(java),
                "-cp",
                str(jar),
                "tlc2.TLC",
                "-metadir",
                str(work / f"states-{module}"),
                "-config",
                str(work / config),
                str(work / module),
            ],
            cwd=work,
            capture_output=True,
            text=True,
            timeout=90,
        )

    good = run("BargeG11.tla", "BargeG11.cfg")
    assert good.returncode == 0, good.stdout + good.stderr
    assert "No error has been found" in good.stdout

    broken = run("BargeG11Broken.tla", "BargeG11Broken.cfg")
    assert broken.returncode != 0, broken.stdout + broken.stderr
    assert "NoSplitBrain" in broken.stdout + broken.stderr


class G11StateMachine(RuleBasedStateMachine):
    """Stateful property test exercising real G11 kernel functions under chaos."""

    def __init__(self) -> None:
        super().__init__()
        self.rates = Rates(block=BlockTime(seconds=6.0, source="hypothesis"))
        self.max_usd_hr = 1.0
        self.budget_usd = 1.0
        self.max_epochs = 4
        self.t0 = 1_800_000_000.0
        self.now = self.t0
        self.deadline = self.t0 + 3600.0
        self.attempts: list[AttemptCost] = []
        self.accepted: list[CheckpointManifest] = []
        self.zombie_epochs: list[int] = []
        self.active_epoch = 0
        self.ckpt_epoch = 0
        self.ckpt_step = 0
        self.live_step = 0
        self.lost_intervals = 0
        self.provider_failures = 0
        self.failovers = 0
        self.done = False
        self._start_epoch_attempt()

    def _start_epoch_attempt(self) -> None:
        run = RunCost(
            attempts=tuple(self.attempts),
            budget_usd=self.budget_usd,
            max_usd_hr=self.max_usd_hr,
        )
        hours_left = max(0.0, (self.deadline - self.now) / SECONDS_PER_HOUR)
        alloc_hours = runtime_hours_for_attempt(run, self.rates, self.now, hours_left)
        if alloc_hours * SECONDS_PER_HOUR < MIN_FAILOVER_RUNTIME_S:
            self.done = True
            return
        uact = float(self.rates.uact_ceiling(self.max_usd_hr))
        attempt_deadline = min(self.deadline, self.now + alloc_hours * SECONDS_PER_HOUR)
        self.attempts.append(
            AttemptCost(
                epoch=self.active_epoch,
                phase=BoxPhase.READY,
                uact_per_block=uact,
                leased_at=self.now,
                closed_at=None,
                runtime_deadline=attempt_deadline,
            )
        )

    @initialize(
        budget_mult=st.floats(min_value=0.30, max_value=3.0),
        max_epochs=st.integers(min_value=2, max_value=5),
        max_usd_hr=st.sampled_from([0.50, 1.0, 2.0]),
        block_s=st.sampled_from([2.0, 6.0, 10.0]),
    )
    def setup_run(
        self, budget_mult: float, max_epochs: int, max_usd_hr: float, block_s: float
    ) -> None:
        self.rates = Rates(block=BlockTime(seconds=block_s, source="hypothesis"))
        self.max_usd_hr = max_usd_hr
        self.budget_usd = round(max_usd_hr * budget_mult, 4)
        self.max_epochs = max_epochs
        self.t0 = 1_800_000_000.0
        self.now = self.t0
        self.deadline = self.t0 + 2.0 * SECONDS_PER_HOUR
        self.attempts = []
        self.accepted = []
        self.zombie_epochs = []
        self.active_epoch = 0
        self.ckpt_epoch = 0
        self.ckpt_step = 0
        self.live_step = 0
        self.lost_intervals = 0
        self.provider_failures = 0
        self.failovers = 0
        self.done = False
        self._start_epoch_attempt()

    @precondition(lambda self: not self.done)
    @rule()
    def write_checkpoint(self) -> None:
        if self.live_step == self.ckpt_step:
            self.live_step = self.ckpt_step + 1
        manifest = _make_manifest(
            "hyp-run",
            self.active_epoch,
            self.live_step,
            self.now,
            f"e{self.active_epoch}-s{self.live_step}",
        )
        assert fenced_epoch_valid(self.active_epoch, manifest.epoch)
        assert can_accept_manifest(self.ckpt_epoch, self.ckpt_step, manifest)
        self.accepted.append(manifest)
        self.ckpt_epoch = manifest.epoch
        self.ckpt_step = manifest.step
        assert select_latest_manifest(self.accepted) == manifest

    @precondition(lambda self: not self.done and self.live_step == self.ckpt_step)
    @rule()
    def advance_interval_unflushed(self) -> None:
        self.live_step = self.ckpt_step + 1

    @rule(
        epoch_offset=st.integers(min_value=1, max_value=4),
        step_bump=st.integers(min_value=0, max_value=50),
    )
    def zombie_write_attempt(self, epoch_offset: int, step_bump: int) -> None:
        if self.zombie_epochs:
            ze = self.zombie_epochs[epoch_offset % len(self.zombie_epochs)]
        elif self.active_epoch > 0:
            ze = max(0, self.active_epoch - epoch_offset)
        else:
            return
        fence_epoch = self.active_epoch + 1 if self.done else self.active_epoch
        cand_step = self.ckpt_step + step_bump
        zombie_manifest = _make_manifest("hyp-run", ze, cand_step, self.now, "zombie")
        assert not fenced_epoch_valid(fence_epoch, zombie_manifest.epoch)
        if not self.done and self.ckpt_epoch == self.active_epoch:
            assert not can_accept_manifest(self.ckpt_epoch, self.ckpt_step, zombie_manifest)

    @precondition(lambda self: not self.done)
    @rule(
        zombie_unconfirmed=st.booleans(),
        death_kind=st.sampled_from([Kind.JOB_LOST, Kind.BOX_UNREACHABLE, Kind.START_FAILED]),
    )
    def provider_death(self, zombie_unconfirmed: bool, death_kind: Kind) -> None:
        lost_here = self.live_step - self.ckpt_step
        assert 0 <= lost_here <= 1
        self.lost_intervals += lost_here
        self.provider_failures += 1
        self.live_step = self.ckpt_step

        current = self.attempts[-1]
        if zombie_unconfirmed:
            self.attempts[-1] = replace(current, phase=BoxPhase.CLOSE_UNCONFIRMED, closed_at=None)
            self.zombie_epochs.append(self.active_epoch)
        else:
            self.attempts[-1] = replace(current, phase=BoxPhase.CLOSED, closed_at=self.now)

        fc = classify_failure(death_kind)
        assert fc is FailureClass.PROVIDER_DEATH
        run = RunCost(
            attempts=tuple(self.attempts),
            budget_usd=self.budget_usd,
            max_usd_hr=self.max_usd_hr,
        )
        dec = decide_failover(
            run,
            self.rates,
            self.now,
            self.deadline,
            fc,
            self.active_epoch,
            self.max_epochs,
        )
        if not dec.should_failover:
            assert dec.next_epoch is None
            self.done = True
            return
        assert dec.next_epoch == self.active_epoch + 1
        self.active_epoch = dec.next_epoch
        self.failovers += 1
        self._start_epoch_attempt()

    @rule(mode=st.integers(min_value=0, max_value=3))
    def mid_sync_cut(self, mode: int) -> None:
        if mode == 0:
            try:
                json.loads('{"run_id": "cut", ')
            except json.JSONDecodeError:
                return
            raise AssertionError("truncated manifest JSON unexpectedly parsed")
        bad_payloads = [
            {
                "run_id": "hyp-run",
                "epoch": self.active_epoch,
                "created_at": self.now,
                "files": [],
            },
            {
                "run_id": "hyp-run",
                "epoch": -1,
                "step": self.ckpt_step + 1,
                "created_at": self.now,
                "files": [],
            },
            {
                "run_id": "hyp-run",
                "epoch": self.active_epoch,
                "step": self.ckpt_step + 1,
                "created_at": self.now,
                "files": [{"rel_path": "../bad", "size": 10, "sha256": _sha256_tag("bad")}],
            },
        ]
        try:
            CheckpointManifest.from_dict(bad_payloads[mode - 1])
        except InvalidInput:
            return
        raise AssertionError("corrupt manifest unexpectedly accepted")

    @precondition(lambda self: not self.done)
    @rule(exit_code=st.integers(min_value=1, max_value=255))
    def user_code_failure(self, exit_code: int) -> None:
        fc = classify_failure(Kind.JOB_FAILED, job_exit=exit_code)
        assert fc is FailureClass.USER_CODE_FAILURE
        current = self.attempts[-1]
        self.attempts[-1] = replace(current, phase=BoxPhase.CLOSED, closed_at=self.now)
        run = RunCost(
            attempts=tuple(self.attempts),
            budget_usd=self.budget_usd,
            max_usd_hr=self.max_usd_hr,
        )
        prior_failovers = self.failovers
        dec = decide_failover(
            run,
            self.rates,
            self.now,
            self.deadline,
            fc,
            self.active_epoch,
            self.max_epochs,
        )
        assert not dec.should_failover
        assert dec.next_epoch is None
        assert self.failovers == prior_failovers
        self.done = True

    @precondition(lambda self: not self.done)
    @rule(dt_seconds=st.floats(min_value=1.0, max_value=600.0))
    def advance_clock(self, dt_seconds: float) -> None:
        current = self.attempts[-1]
        if self.now + dt_seconds >= current.runtime_deadline:
            self.now = current.runtime_deadline
            self.attempts[-1] = replace(current, phase=BoxPhase.CLOSED, closed_at=self.now)
            self.done = True
        else:
            self.now += dt_seconds

    @invariant()
    def check_g11_invariants(self) -> None:
        # 1. Zero split-brain: checkpoint epoch never exceeds active_epoch
        assert self.ckpt_epoch <= self.active_epoch
        # 2. Monotonic (ckpt_epoch, ckpt_step) across all accepted manifests
        for prev, curr in itertools.pairwise(self.accepted):
            assert (prev.epoch, prev.step) < (curr.epoch, curr.step)
            assert prev.epoch <= curr.epoch
        if self.accepted:
            latest = select_latest_manifest(self.accepted)
            assert latest is not None
            assert (latest.epoch, latest.step) == (self.ckpt_epoch, self.ckpt_step)
        # 3. Worst-case spend + next attempt allocation <= budget
        run = RunCost(
            attempts=tuple(self.attempts),
            budget_usd=self.budget_usd,
            max_usd_hr=self.max_usd_hr,
        )
        spend_now = worst_case_spend(run, self.rates, self.now)
        assert spend_now <= self.budget_usd + 1e-9
        left = remaining_budget(run, self.rates, self.now)
        assert left is not None and left >= -1e-9
        hours_left = max(0.0, (self.deadline - self.now) / SECONDS_PER_HOUR)
        next_hours = runtime_hours_for_attempt(run, self.rates, self.now, hours_left)
        assert spend_now + next_hours * self.max_usd_hr <= self.budget_usd + 1e-9
        if self.attempts and self.attempts[-1].phase is BoxPhase.READY:
            deadline_spend = worst_case_spend(run, self.rates, self.attempts[-1].runtime_deadline)
            assert deadline_spend <= self.budget_usd + 1e-9
        # 4. Bounded work loss <= 1 sync interval per provider failure
        assert 0 <= self.live_step - self.ckpt_step <= 1
        assert self.lost_intervals <= self.provider_failures


def test_g11_hypothesis_state_machine() -> None:
    run_state_machine_as_test(
        G11StateMachine,
        settings=settings(max_examples=300, stateful_step_count=40, deadline=2000),
    )


def test_g11_chaos_simulator_5000_seeds() -> None:
    env = dict(os.environ)
    src_path = str(ROOT / "src")
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{src_path}:{existing}" if existing else src_path
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "simulate_g11.py"), "--seeds", "5000"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "5000 G11 chaos seeds ok" in result.stdout
