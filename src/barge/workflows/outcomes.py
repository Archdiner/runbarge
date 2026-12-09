from __future__ import annotations

from ..akash.ops import DefinitiveError, TransientError
from ..kernel.outcome import Failure, Kind, Outcome
from ..remote.client import AgentError, ProviderUnreachable
from ..store.db import NameTaken

AKASH_DOWN = "cannot reach https://console-api.akash.network on 443; check the network"


def to_outcome(exc: BaseException) -> Outcome | None:
    if isinstance(exc, Failure):
        return exc.outcome()
    if isinstance(exc, ProviderUnreachable):
        return Outcome(
            Kind.BOX_UNREACHABLE,
            {"provider": exc.obs.value},
            f"the box did not answer: {exc.detail}. It may still be billing",
            ("barge ls", "barge status NAME"),
        )
    if isinstance(exc, AgentError):
        if exc.status == 404:
            return Outcome(Kind.NOT_FOUND, {}, exc.message)
        if exc.status == 403:
            return Outcome(
                Kind.BOX_UNREACHABLE,
                {},
                "the box token was rejected",
                ("barge ls", "barge down NAME"),
            )
        return Outcome(Kind.INVALID_INPUT, {}, exc.message)
    if isinstance(exc, DefinitiveError):
        if exc.status in (401, 403):
            return Outcome(
                Kind.AKASH_REJECTED,
                {},
                "the Akash key was rejected. Run `barge login` with a new Console API key",
                ("barge login",),
            )
        if exc.status == 402:
            return Outcome(
                Kind.AKASH_REJECTED,
                {},
                "Akash says insufficient funds. "
                "Top up at https://console.akash.network, then retry",
            )
        return Outcome(Kind.AKASH_REJECTED, {}, f"Akash returned {exc.status}: {exc.message}")
    if isinstance(exc, TransientError):
        return Outcome(Kind.AKASH_REJECTED, {}, f"{AKASH_DOWN} ({exc})", ("barge doctor",))
    if isinstance(exc, NameTaken):
        return Outcome(
            Kind.INVALID_INPUT, {}, f"the name is held by run {exc.existing}", ("barge ls",)
        )
    return None
