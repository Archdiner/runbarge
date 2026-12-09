from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from enum import StrEnum


class BoxPhase(StrEnum):
    INTENT = "intent"
    CREATING = "creating"
    CREATE_UNKNOWN = "create_unknown"
    BIDDING = "bidding"
    LEASED = "leased"
    BOOTING = "booting"
    READY = "ready"
    CLOSING = "closing"
    CLOSE_UNCONFIRMED = "close_unconfirmed"
    CLOSED = "closed"
    ABANDONED = "abandoned"


class ChainObs(StrEnum):
    UNKNOWN = "unknown"
    ACTIVE = "active"
    MISSING = "missing"
    CLOSED_VERIFIED = "closed_verified"


class ProviderObs(StrEnum):
    UNSEEN = "unseen"
    REACHABLE = "reachable"
    HTTP404 = "http404"
    TIMEOUT = "timeout"


class BoxEvent(StrEnum):
    POST_SENT = "post_sent"
    POST_REJECTED = "post_rejected"
    POST_AMBIGUOUS = "post_ambiguous"
    DEPLOYMENT_CREATED = "deployment_created"
    DEPLOYMENT_ABSENT = "deployment_absent"
    LEASE_CREATED = "lease_created"
    NO_OFFER = "no_offer"
    URI_SEEN = "uri_seen"
    HEALTH_OK = "health_ok"
    START_FAILED = "start_failed"
    CANCEL = "cancel"
    CLOSE_REQUESTED = "close_requested"
    BUDGET_EXHAUSTED = "budget_exhausted"
    DEADLINE_REACHED = "deadline_reached"
    CHAIN_CLOSED = "chain_closed"
    CLOSE_TIMEOUT = "close_timeout"
    CHAIN_ACTIVE = "chain_active"
    CHAIN_MISSING = "chain_missing"
    PROVIDER_OK = "provider_ok"
    PROVIDER_404 = "provider_404"
    PROVIDER_TIMEOUT = "provider_timeout"


class Effect(StrEnum):
    POST_DEPLOYMENT = "post_deployment"
    CLOSE_DEPLOYMENT = "close_deployment"
    FIND_BY_TAG = "find_by_tag"
    LEDGER_ROW = "ledger_row"
    FREE_NAME = "free_name"
    REPORT_UNCONFIRMED = "report_unconfirmed"


TERMINAL: frozenset[BoxPhase] = frozenset({BoxPhase.CLOSED, BoxPhase.ABANDONED})

HAS_DEPLOYMENT: frozenset[BoxPhase] = frozenset(
    {
        BoxPhase.BIDDING,
        BoxPhase.LEASED,
        BoxPhase.BOOTING,
        BoxPhase.READY,
        BoxPhase.CLOSING,
        BoxPhase.CLOSE_UNCONFIRMED,
    }
)

MAY_BILL: frozenset[BoxPhase] = HAS_DEPLOYMENT | {BoxPhase.CREATING, BoxPhase.CREATE_UNKNOWN}

_STOP = (
    BoxEvent.CANCEL,
    BoxEvent.CLOSE_REQUESTED,
    BoxEvent.BUDGET_EXHAUSTED,
    BoxEvent.DEADLINE_REACHED,
)


def _stops(*phases: BoxPhase) -> dict[tuple[BoxPhase, BoxEvent], BoxPhase]:
    return {(phase, event): BoxPhase.CLOSING for phase in phases for event in _STOP}


def _chain_closes(*phases: BoxPhase) -> dict[tuple[BoxPhase, BoxEvent], BoxPhase]:
    return {(phase, BoxEvent.CHAIN_CLOSED): BoxPhase.CLOSED for phase in phases}


BOX_TRANSITIONS: Mapping[tuple[BoxPhase, BoxEvent], BoxPhase] = {
    (BoxPhase.INTENT, BoxEvent.POST_SENT): BoxPhase.CREATING,
    (BoxPhase.INTENT, BoxEvent.CANCEL): BoxPhase.ABANDONED,
    (BoxPhase.INTENT, BoxEvent.CLOSE_REQUESTED): BoxPhase.ABANDONED,
    (BoxPhase.INTENT, BoxEvent.BUDGET_EXHAUSTED): BoxPhase.ABANDONED,
    (BoxPhase.INTENT, BoxEvent.DEADLINE_REACHED): BoxPhase.ABANDONED,
    (BoxPhase.CREATING, BoxEvent.POST_REJECTED): BoxPhase.ABANDONED,
    (BoxPhase.CREATING, BoxEvent.POST_AMBIGUOUS): BoxPhase.CREATE_UNKNOWN,
    (BoxPhase.CREATING, BoxEvent.DEPLOYMENT_CREATED): BoxPhase.BIDDING,
    (BoxPhase.CREATE_UNKNOWN, BoxEvent.DEPLOYMENT_CREATED): BoxPhase.BIDDING,
    (BoxPhase.CREATE_UNKNOWN, BoxEvent.DEPLOYMENT_ABSENT): BoxPhase.ABANDONED,
    (BoxPhase.BIDDING, BoxEvent.LEASE_CREATED): BoxPhase.LEASED,
    (BoxPhase.BIDDING, BoxEvent.NO_OFFER): BoxPhase.CLOSING,
    (BoxPhase.LEASED, BoxEvent.URI_SEEN): BoxPhase.BOOTING,
    (BoxPhase.LEASED, BoxEvent.START_FAILED): BoxPhase.CLOSING,
    (BoxPhase.BOOTING, BoxEvent.HEALTH_OK): BoxPhase.READY,
    (BoxPhase.BOOTING, BoxEvent.START_FAILED): BoxPhase.CLOSING,
    (BoxPhase.BIDDING, BoxEvent.START_FAILED): BoxPhase.CLOSING,
    (BoxPhase.READY, BoxEvent.HEALTH_OK): BoxPhase.READY,
    (BoxPhase.CLOSING, BoxEvent.CLOSE_TIMEOUT): BoxPhase.CLOSE_UNCONFIRMED,
    (BoxPhase.CLOSE_UNCONFIRMED, BoxEvent.CANCEL): BoxPhase.CLOSING,
    (BoxPhase.CLOSE_UNCONFIRMED, BoxEvent.CLOSE_REQUESTED): BoxPhase.CLOSING,
    **_stops(BoxPhase.BIDDING, BoxPhase.LEASED, BoxPhase.BOOTING, BoxPhase.READY),
    **_chain_closes(
        BoxPhase.BIDDING,
        BoxPhase.LEASED,
        BoxPhase.BOOTING,
        BoxPhase.READY,
        BoxPhase.CLOSING,
        BoxPhase.CLOSE_UNCONFIRMED,
    ),
}

ENTRY_EFFECTS: Mapping[BoxPhase, tuple[Effect, ...]] = {
    BoxPhase.CREATING: (Effect.POST_DEPLOYMENT,),
    BoxPhase.CREATE_UNKNOWN: (Effect.FIND_BY_TAG,),
    BoxPhase.CLOSING: (Effect.CLOSE_DEPLOYMENT,),
    BoxPhase.CLOSE_UNCONFIRMED: (Effect.REPORT_UNCONFIRMED,),
    BoxPhase.CLOSED: (Effect.LEDGER_ROW, Effect.FREE_NAME),
    BoxPhase.ABANDONED: (Effect.LEDGER_ROW, Effect.FREE_NAME),
}

STOP_EVENTS: frozenset[BoxEvent] = frozenset(_STOP)

_CHAIN_EVIDENCE: Mapping[BoxEvent, ChainObs] = {
    BoxEvent.CHAIN_ACTIVE: ChainObs.ACTIVE,
    BoxEvent.CHAIN_MISSING: ChainObs.MISSING,
    BoxEvent.CHAIN_CLOSED: ChainObs.CLOSED_VERIFIED,
    BoxEvent.DEPLOYMENT_CREATED: ChainObs.ACTIVE,
}

_PROVIDER_EVIDENCE: Mapping[BoxEvent, ProviderObs] = {
    BoxEvent.PROVIDER_OK: ProviderObs.REACHABLE,
    BoxEvent.HEALTH_OK: ProviderObs.REACHABLE,
    BoxEvent.PROVIDER_404: ProviderObs.HTTP404,
    BoxEvent.PROVIDER_TIMEOUT: ProviderObs.TIMEOUT,
}


@dataclass(frozen=True)
class BoxState:
    phase: BoxPhase = BoxPhase.INTENT
    chain: ChainObs = ChainObs.UNKNOWN
    provider: ProviderObs = ProviderObs.UNSEEN
    cancel: bool = False

    @property
    def terminal(self) -> bool:
        return self.phase in TERMINAL

    @property
    def may_bill(self) -> bool:
        return self.phase in MAY_BILL


def transition(state: BoxState, event: BoxEvent) -> tuple[BoxState, tuple[Effect, ...]]:
    if state.phase in TERMINAL:
        return state, ()
    evidence = replace(
        state,
        chain=_CHAIN_EVIDENCE.get(event, state.chain),
        provider=_PROVIDER_EVIDENCE.get(event, state.provider),
        cancel=state.cancel or event is BoxEvent.CANCEL,
    )
    target = BOX_TRANSITIONS.get((state.phase, event))
    if target is None:
        return evidence, ()
    moved = replace(evidence, phase=target)
    effects = ENTRY_EFFECTS.get(target, ()) if target is not state.phase else ()
    if (
        moved.cancel
        and event is not BoxEvent.CLOSE_TIMEOUT
        and moved.phase is not BoxPhase.CLOSE_UNCONFIRMED
        and (moved.phase, BoxEvent.CANCEL) in BOX_TRANSITIONS
    ):
        follow, more = transition(moved, BoxEvent.CANCEL)
        return follow, effects + more
    return moved, effects


class JobPhase(StrEnum):
    SUBMITTED = "submitted"
    RUNNING = "running"
    KILLING = "killing"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    KILLED = "killed"
    LOST = "lost"


class JobEvent(StrEnum):
    AGENT_ACCEPTED = "agent_accepted"
    AGENT_REFUSED = "agent_refused"
    REPORT_RUNNING = "report_running"
    EXIT_ZERO = "exit_zero"
    EXIT_NONZERO = "exit_nonzero"
    KILL_SENT = "kill_sent"
    REPORT_KILLED = "report_killed"
    REPORT_LOST = "report_lost"
    BOX_CLOSED = "box_closed"


JOB_TERMINAL: frozenset[JobPhase] = frozenset(
    {JobPhase.SUCCEEDED, JobPhase.FAILED, JobPhase.KILLED, JobPhase.LOST}
)

_LIVE_JOB = (JobPhase.SUBMITTED, JobPhase.RUNNING, JobPhase.KILLING)

JOB_TRANSITIONS: Mapping[tuple[JobPhase, JobEvent], JobPhase] = {
    (JobPhase.SUBMITTED, JobEvent.AGENT_ACCEPTED): JobPhase.RUNNING,
    (JobPhase.SUBMITTED, JobEvent.AGENT_REFUSED): JobPhase.LOST,
    (JobPhase.SUBMITTED, JobEvent.REPORT_RUNNING): JobPhase.RUNNING,
    (JobPhase.RUNNING, JobEvent.REPORT_RUNNING): JobPhase.RUNNING,
    (JobPhase.RUNNING, JobEvent.KILL_SENT): JobPhase.KILLING,
    (JobPhase.KILLING, JobEvent.REPORT_RUNNING): JobPhase.KILLING,
    **{(phase, JobEvent.EXIT_ZERO): JobPhase.SUCCEEDED for phase in _LIVE_JOB},
    **{(phase, JobEvent.EXIT_NONZERO): JobPhase.FAILED for phase in _LIVE_JOB},
    **{(phase, JobEvent.REPORT_LOST): JobPhase.LOST for phase in _LIVE_JOB},
    **{(phase, JobEvent.REPORT_KILLED): JobPhase.KILLED for phase in _LIVE_JOB},
    **{(phase, JobEvent.BOX_CLOSED): JobPhase.LOST for phase in _LIVE_JOB},
}


def job_transition(phase: JobPhase, event: JobEvent) -> JobPhase:
    if phase in JOB_TERMINAL:
        return phase
    return JOB_TRANSITIONS.get((phase, event), phase)


AGENT_JOB_STATES: frozenset[str] = frozenset({"running", "exited", "killed", "lost"})


def job_event_from_report(state: str, exit_code: int | None) -> JobEvent:
    if state == "running":
        return JobEvent.REPORT_RUNNING
    if state == "exited" and exit_code == 0:
        return JobEvent.EXIT_ZERO
    if state == "exited" and exit_code is not None:
        return JobEvent.EXIT_NONZERO
    if state == "killed":
        return JobEvent.REPORT_KILLED
    return JobEvent.REPORT_LOST
