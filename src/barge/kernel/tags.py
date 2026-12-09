from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from .ids import InstallId, RunId

RUN_ID_ENV = "BARGE_RUN_ID"
REDACTED_PREFIX = "ac-secret://"
DEFAULT_PLACEMENT = "dcloud"

_PLACEMENT = re.compile(r"dcloud-([0-9a-f]{16})-([0-9a-f]{16})")
_RUN = re.compile(r"([0-9a-f]{16}):([0-9a-f]{16})")


class Owner(StrEnum):
    THIS_INSTALL = "this_install"
    OTHER_INSTALL = "other_install"
    BARGE_UNKNOWN = "barge_unknown"
    NOT_BARGE = "not_barge"


@dataclass(frozen=True)
class Tag:
    owner: Owner
    run: RunId | None = None


def placement_name(run: RunId | None) -> str:
    if run is None:
        return DEFAULT_PLACEMENT
    return "dcloud-" + run.replace(":", "-")


def read_tag(sdl: str, installation: InstallId) -> Tag:
    env = re.search(rf"{re.escape(RUN_ID_ENV)}=([^\s\"']+)", sdl)
    run: RunId | None = None
    if env and not env.group(1).startswith(REDACTED_PREFIX) and _RUN.fullmatch(env.group(1)):
        run = RunId(env.group(1))
    if run is None:
        found = _PLACEMENT.search(sdl)
        if found:
            run = RunId(f"{found.group(1)}:{found.group(2)}")
    if run is None:
        return Tag(Owner.BARGE_UNKNOWN) if env else Tag(Owner.NOT_BARGE)
    if run.startswith(f"{installation}:"):
        return Tag(Owner.THIS_INSTALL, run)
    return Tag(Owner.OTHER_INSTALL, run)
