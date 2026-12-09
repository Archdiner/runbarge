import re

UNKNOWN_TAG = "barge:unknown"

_PLACEMENT = re.compile(r"dcloud-([0-9a-f]{16})-([0-9a-f]{16})")


def placement_name(run_id: str, default: str = "dcloud") -> str:
    if run_id and ":" in run_id:
        return "dcloud-" + run_id.replace(":", "-")
    return default


def tag_from_sdl(sdl: str, env: str = "BARGE_RUN_ID") -> str:
    match = re.search(rf"{re.escape(env)}=([^\s\"']+)", sdl)
    if match and not match.group(1).startswith("ac-secret://"):
        return match.group(1)
    found = _PLACEMENT.search(sdl)
    if found:
        return f"{found.group(1)}:{found.group(2)}"
    return UNKNOWN_TAG if match else ""
