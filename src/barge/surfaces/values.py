from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..kernel.outcome import InvalidInput
from .registry import Arg, Command

_TYPES: Mapping[str, tuple[type, ...]] = {
    "str": (str,),
    "int": (int,),
    "float": (int, float),
    "bool": (bool,),
}


def _coerce(arg: Arg, value: Any) -> Any:
    if arg.many or arg.rest:
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise InvalidInput(f"{arg.name} must be a list of strings")
        return list(value)
    allowed = _TYPES[arg.kind]
    if isinstance(value, bool) and arg.kind != "bool":
        raise InvalidInput(f"{arg.name} must be {arg.kind}")
    if not isinstance(value, allowed):
        raise InvalidInput(f"{arg.name} must be {arg.kind}")
    if arg.kind == "float" and isinstance(value, (int, float)):
        return float(value)
    return value


def values_for(command: Command, raw: Mapping[str, Any]) -> dict[str, Any]:
    known = {a.name: a for a in command.args}
    unknown = sorted(set(raw) - set(known))
    if unknown:
        raise InvalidInput(f"{command.verb} does not take {', '.join(unknown)}")
    out: dict[str, Any] = {}
    for name, arg in known.items():
        if name in raw and raw[name] is not None:
            out[name] = _coerce(arg, raw[name])
        elif arg.required:
            raise InvalidInput(f"{command.verb} needs {name}")
        else:
            out[name] = [] if arg.many else arg.default
    return out
