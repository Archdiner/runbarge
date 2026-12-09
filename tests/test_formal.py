"""Exhaustive model checks over the real box and job reducers.

Every check below drives ``barge.kernel.state`` and ``barge.kernel.accounting``
directly. Nothing reimplements the transition tables: the BFS walks the exact
functions the lifecycle code calls at runtime.
"""

from __future__ import annotations

import itertools
import shutil
import subprocess
import sys
from collections import deque
from dataclasses import dataclass
from pathlib import Path

from barge.kernel.accounting import (
    AttemptCost,
    BlockTime,
    Rates,
    RunCost,
    attempt_billable_end,
    attempt_spend,
    budget_exhausted,
    remaining_budget,
    runtime_hours_for_attempt,
    worst_case_spend,
)
from barge.kernel.state import (
    JOB_TERMINAL,
    MAY_BILL,
    TERMINAL,
    BoxEvent,
    BoxPhase,
    BoxState,
    Effect,
    JobEvent,
    JobPhase,
    job_transition,
    transition,
)

ROOT = Path(__file__).resolve().parents[1]
BOX_REACHABLE_STATES = 182
JOB_REACHABLE_STATES = 7


@dataclass(frozen=True)
class BoxEdge:
    source: BoxState
    event: BoxEvent
    target: BoxState
    effects: tuple[Effect, ...]


def _explore_box() -> tuple[frozenset[BoxState], tuple[BoxEdge, ...]]:
    start = BoxState()
    seen = {start}
    queue: deque[BoxState] = deque([start])
    edges: list[BoxEdge] = []
    while queue:
        state = queue.popleft()
        for event in BoxEvent:
            target, effects = transition(state, event)
            edges.append(BoxEdge(state, event, target, effects))
            if target not in seen:
                seen.add(target)
                queue.append(target)
    return frozenset(seen), tuple(edges)


BOX_STATES, BOX_EDGES = _explore_box()


def _distances_to(edges: tuple[BoxEdge, ...], targets: set[BoxState]) -> dict[BoxState, int]:
    reverse: dict[BoxState, set[BoxState]] = {}
    for edge in edges:
        reverse.setdefault(edge.target, set()).add(edge.source)
    distance = {state: 0 for state in targets}
    queue: deque[BoxState] = deque(targets)
    while queue:
        current = queue.popleft()
        for previous in reverse.get(current, set()):
            if previous not in distance:
                distance[previous] = distance[current] + 1
                queue.append(previous)
    return distance


def _terminal_box_states() -> set[BoxState]:
    return {state for state in BOX_STATES if state.phase in TERMINAL}


def test_statechart_has_no_drift() -> None:
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "statechart.py"), "--check"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    chart = (ROOT / "docs" / "statechart.mmd").read_text(encoding="utf-8")
    missing = [phase.value for phase in (*BoxPhase, *JobPhase) if f'"{phase.value}"' not in chart]
    assert not missing, f"phases missing from docs/statechart.mmd: {missing}"


def test_box_reachable_state_space_is_exact() -> None:
    assert len(BOX_STATES) == BOX_REACHABLE_STATES
    assert len(BOX_STATES) > 0
    assert {state.phase for state in BOX_STATES} == set(BoxPhase)
    assert {state.phase for state in BOX_STATES if state.may_bill} == set(MAY_BILL)


def test_box_closed_is_terminal() -> None:
    for state in BOX_STATES:
        if state.phase not in TERMINAL:
            continue
        for event in BoxEvent:
            target, effects = transition(state, event)
            assert target == state
            assert effects == ()


def test_box_only_chain_closed_reaches_closed() -> None:
    for edge in BOX_EDGES:
        if edge.target.phase is BoxPhase.CLOSED and edge.source.phase is not BoxPhase.CLOSED:
            assert edge.event is BoxEvent.CHAIN_CLOSED, edge
        if (
            edge.event
            in {
                BoxEvent.CHAIN_MISSING,
                BoxEvent.PROVIDER_404,
                BoxEvent.PROVIDER_TIMEOUT,
            }
            and edge.source.phase is not BoxPhase.CLOSED
        ):
            assert edge.target.phase is not BoxPhase.CLOSED, edge


def test_box_close_timeout_never_bounces() -> None:
    closing = [state for state in BOX_STATES if state.phase is BoxPhase.CLOSING]
    assert {state.cancel for state in closing} == {False, True}
    for state in closing:
        target, effects = transition(state, BoxEvent.CLOSE_TIMEOUT)
        assert target.phase is BoxPhase.CLOSE_UNCONFIRMED, state
        assert target.phase is not BoxPhase.CLOSING, state
        assert Effect.REPORT_UNCONFIRMED in effects, state
        assert effects == (Effect.REPORT_UNCONFIRMED,), state


def test_box_deadlock_freedom() -> None:
    distance = _distances_to(BOX_EDGES, _terminal_box_states())
    for state in BOX_STATES:
        assert state in distance, f"no path to terminal from {state}"


def test_box_g1_no_orphan_spend() -> None:
    closed_states = {state for state in BOX_STATES if state.phase is BoxPhase.CLOSED}
    closed_distance = _distances_to(BOX_EDGES, closed_states)
    for state in BOX_STATES:
        if state.may_bill:
            assert state in closed_distance, f"may-bill state cannot reach CLOSED: {state}"
    for edge in BOX_EDGES:
        if Effect.FREE_NAME not in edge.effects:
            continue
        assert edge.target.phase in TERMINAL, edge
        assert edge.source.phase is not edge.target.phase, edge
        assert not edge.target.may_bill, edge


def test_box_g2_ownership_and_effects() -> None:
    entry_only: dict[Effect, frozenset[BoxPhase]] = {
        Effect.POST_DEPLOYMENT: frozenset({BoxPhase.CREATING}),
        Effect.FIND_BY_TAG: frozenset({BoxPhase.CREATE_UNKNOWN}),
        Effect.CLOSE_DEPLOYMENT: frozenset({BoxPhase.CLOSING}),
        Effect.REPORT_UNCONFIRMED: frozenset({BoxPhase.CLOSE_UNCONFIRMED}),
        Effect.LEDGER_ROW: TERMINAL,
        Effect.FREE_NAME: TERMINAL,
    }
    entry_effects: dict[BoxPhase, set[Effect]] = {
        BoxPhase.CREATING: {Effect.POST_DEPLOYMENT},
        BoxPhase.CREATE_UNKNOWN: {Effect.FIND_BY_TAG},
        BoxPhase.CLOSING: {Effect.CLOSE_DEPLOYMENT},
        BoxPhase.CLOSE_UNCONFIRMED: {Effect.REPORT_UNCONFIRMED},
        BoxPhase.CLOSED: {Effect.LEDGER_ROW, Effect.FREE_NAME},
        BoxPhase.ABANDONED: {Effect.LEDGER_ROW, Effect.FREE_NAME},
    }
    for edge in BOX_EDGES:
        for effect in edge.effects:
            assert edge.target.phase in entry_only[effect], edge
            assert edge.source.phase is not edge.target.phase, edge
        entering = edge.source.phase is not edge.target.phase
        expected = entry_effects.get(edge.target.phase)
        if entering and expected is not None:
            assert set(edge.effects) == expected, edge
        if not entering:
            assert edge.effects == (), edge
    for edge in BOX_EDGES:
        if edge.source.phase is edge.target.phase:
            continue
        if edge.target.phase in TERMINAL:
            assert edge.effects == (Effect.LEDGER_ROW, Effect.FREE_NAME), edge


def _attempt_grid() -> tuple[AttemptCost, ...]:
    attempts = []
    for phase in BoxPhase:
        for uact in (0.0, 1.0, 1000.0, 1e6):
            for leased in (None, 0.0, 10.0):
                for closed in (None, 20.0, 50.0):
                    for deadline in (30.0, 60.0):
                        attempts.append(
                            AttemptCost(
                                epoch=0,
                                phase=phase,
                                uact_per_block=uact,
                                leased_at=leased,
                                closed_at=closed,
                                runtime_deadline=deadline,
                            )
                        )
    return tuple(attempts)


NOW_VALUES = (0.0, 5.0, 10.0, 25.0, 45.0, 100.0)


def test_g3_budget_cap_respected() -> None:
    rates = Rates(block=BlockTime(seconds=1.0, source="formal"), usd_per_act=1.0)
    attempts = _attempt_grid()
    assert attempts

    close_unconfirmed = tuple(a for a in attempts if a.phase is BoxPhase.CLOSE_UNCONFIRMED)
    assert close_unconfirmed
    for attempt in close_unconfirmed:
        ends = {attempt_billable_end(attempt, now) for now in NOW_VALUES}
        assert ends == {attempt.runtime_deadline}, attempt
        spends = {attempt_spend(attempt, rates, now) for now in NOW_VALUES}
        assert len(spends) == 1, attempt
        assert attempt_spend(attempt, rates, 0.0) == attempt_spend(attempt, rates, 1000.0)

    for attempt in attempts:
        previous = -1.0
        for now in sorted(NOW_VALUES):
            spend = attempt_spend(attempt, rates, now)
            assert spend >= 0.0
            assert spend >= previous - 1e-12, (attempt, now)
            previous = spend

    budget = 10.0
    max_usd_hr = 1.0
    for first, second in itertools.pairwise(attempts):
        single = RunCost(attempts=(first,), budget_usd=budget, max_usd_hr=max_usd_hr)
        pair = RunCost(attempts=(first, second), budget_usd=budget, max_usd_hr=max_usd_hr)
        previous = -1.0
        for now in sorted(NOW_VALUES):
            pair_spend = worst_case_spend(pair, rates, now)
            assert pair_spend >= worst_case_spend(single, rates, now) - 1e-12
            assert pair_spend >= previous - 1e-12
            previous = pair_spend

    attempt_sets = (
        (),
        (attempts[0],),
        (attempts[1], attempts[99]),
        (attempts[200], attempts[400], attempts[600]),
    )
    for run_attempts in attempt_sets:
        for run_budget in (None, 0.0, 0.01, 1.0, 10.0):
            for rate in (0.05, 1.0, 4.0):
                run = RunCost(attempts=run_attempts, budget_usd=run_budget, max_usd_hr=rate)
                for now in NOW_VALUES:
                    spend = worst_case_spend(run, rates, now)
                    assert spend >= 0.0
                    left = remaining_budget(run, rates, now)
                    exhausted = budget_exhausted(run, rates, now)
                    if run_budget is None:
                        assert left is None
                        assert exhausted is False
                    else:
                        assert left is not None
                        assert exhausted == (left <= 0.0)
                    for hours_left in (0.0, 0.5, 1.0, 24.0):
                        runtime = runtime_hours_for_attempt(run, rates, now, hours_left)
                        assert 0.0 <= runtime <= hours_left + 1e-12
                        if runtime > 0.0 and run_budget is not None:
                            assert spend + runtime * run.max_usd_hr <= run_budget + 1e-9
                        if exhausted:
                            assert runtime == 0.0


def _explore_jobs() -> tuple[frozenset[JobPhase], list[tuple[JobPhase, JobEvent, JobPhase]]]:
    start = JobPhase.SUBMITTED
    seen = {start}
    queue: deque[JobPhase] = deque([start])
    edges: list[tuple[JobPhase, JobEvent, JobPhase]] = []
    while queue:
        phase = queue.popleft()
        for event in JobEvent:
            target = job_transition(phase, event)
            edges.append((phase, event, target))
            if target not in seen:
                seen.add(target)
                queue.append(target)
    return frozenset(seen), edges


JOB_STATES, JOB_EDGES = _explore_jobs()
LIVE_JOB_PHASES = frozenset({JobPhase.SUBMITTED, JobPhase.RUNNING, JobPhase.KILLING})


def test_job_reducer_invariants() -> None:
    assert len(JOB_STATES) == JOB_REACHABLE_STATES
    assert frozenset(JobPhase) == JOB_STATES

    for phase in JOB_STATES:
        if phase not in JOB_TERMINAL:
            continue
        for event in JobEvent:
            assert job_transition(phase, event) is phase, (phase, event)

    for source, event, target in JOB_EDGES:
        if target is JobPhase.SUCCEEDED and source is not JobPhase.SUCCEEDED:
            assert event is JobEvent.EXIT_ZERO, (source, event, target)

    for phase in LIVE_JOB_PHASES:
        assert job_transition(phase, JobEvent.BOX_CLOSED) is JobPhase.LOST
    for phase in JOB_STATES - LIVE_JOB_PHASES:
        for event in JobEvent:
            assert job_transition(phase, event) is phase, (phase, event)

    reverse: dict[JobPhase, set[JobPhase]] = {}
    for source, _event, target in JOB_EDGES:
        reverse.setdefault(target, set()).add(source)
    terminal = frozenset({JobPhase.SUCCEEDED, JobPhase.FAILED, JobPhase.KILLED, JobPhase.LOST})
    distance = {phase: 0 for phase in terminal}
    queue: deque[JobPhase] = deque(terminal)
    while queue:
        current = queue.popleft()
        for previous in reverse.get(current, set()):
            if previous not in distance:
                distance[previous] = distance[current] + 1
                queue.append(previous)
    for phase in JOB_STATES:
        assert phase in distance, f"job phase cannot reach terminal: {phase}"


def test_g7_multi_attempt_monotonicity() -> None:
    start = (BoxPhase.INTENT, None)
    seen = {start}
    queue: deque[tuple[BoxPhase, BoxPhase | None]] = deque([start])
    while queue:
        attempt0, attempt1 = queue.popleft()
        for event in BoxEvent:
            advanced, _effects = transition(BoxState(phase=attempt0), event)
            state = (advanced.phase, attempt1)
            if state not in seen:
                seen.add(state)
                queue.append(state)
        if attempt1 is None:
            if attempt0 in TERMINAL:
                state = (attempt0, BoxPhase.INTENT)
                if state not in seen:
                    seen.add(state)
                    queue.append(state)
        else:
            for event in BoxEvent:
                advanced, _effects = transition(BoxState(phase=attempt1), event)
                state = (attempt0, advanced.phase)
                if state not in seen:
                    seen.add(state)
                    queue.append(state)

    assert (BoxPhase.CREATING, None) in seen
    assert (BoxPhase.CLOSED, BoxPhase.INTENT) in seen
    assert (BoxPhase.CLOSED, BoxPhase.CREATING) in seen
    for attempt0, attempt1 in seen:
        if attempt1 is not None:
            assert attempt0 in TERMINAL, (attempt0, attempt1)
        assert not (attempt0 in MAY_BILL and attempt1 in MAY_BILL)
    for phase in BoxPhase:
        if phase in TERMINAL:
            continue
        assert (phase, BoxPhase.CREATING) not in seen, phase


def test_tlc_specs_present_and_valid(tmp_path: Path) -> None:
    spec = ROOT / "spec"
    names = ("Barge.tla", "Barge.cfg", "BargeBroken.tla", "BargeBroken.cfg")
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

    good = run("Barge.tla", "Barge.cfg")
    assert good.returncode == 0, good.stdout + good.stderr
    assert "No error has been found" in good.stdout

    broken = run("BargeBroken.tla", "BargeBroken.cfg")
    assert broken.returncode != 0, broken.stdout + broken.stderr
