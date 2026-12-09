from __future__ import annotations

import json
from typing import Any

from ... import __version__
from ...kernel.outcome import Kind, Outcome
from ...workflows.outcomes import to_outcome
from ..cli import io
from ..handlers import HANDLERS, Context
from ..registry import COMMAND_REGISTRY, mcp_tools
from ..values import values_for

PROTOCOL = "2024-11-05"
TOOL_VERBS = {t["name"]: t["verb"] for t in mcp_tools()}
LISTED = [{k: v for k, v in t.items() if k != "verb"} for t in mcp_tools()]


def call_tool(ctx: Context, name: str, args: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    verb = TOOL_VERBS.get(name)
    if verb is None:
        return Outcome(Kind.INVALID_INPUT, {}, f"unknown tool {name}").to_json(), True
    try:
        outcome = HANDLERS[verb](ctx, values_for(COMMAND_REGISTRY[verb], args))
    except Exception as exc:
        mapped = to_outcome(exc)
        if mapped is None:
            raise
        outcome = mapped
    doc = outcome.to_json()
    return doc, not outcome.ok


def _result(mid: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def handle(ctx: Context, msg: dict[str, Any]) -> dict[str, Any] | None:
    method = msg.get("method")
    mid = msg.get("id")
    if method == "initialize":
        return _result(
            mid,
            {
                "protocolVersion": PROTOCOL,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "barge", "version": __version__},
            },
        )
    if method in ("notifications/initialized", "initialized") or mid is None:
        return None
    if method == "ping":
        return _result(mid, {})
    if method == "tools/list":
        return _result(mid, {"tools": LISTED})
    if method == "tools/call":
        params = msg.get("params") or {}
        doc, failed = call_tool(ctx, str(params.get("name")), dict(params.get("arguments") or {}))
        text = json.dumps(doc, indent=1, sort_keys=True, default=str)
        return _result(mid, {"content": [{"type": "text", "text": text}], "isError": failed})
    return {
        "jsonrpc": "2.0",
        "id": mid,
        "error": {"code": -32601, "message": f"unknown method {method}"},
    }


def serve(ctx: Context) -> None:
    while True:
        got = io.read_message()
        if got is None:
            return
        msg, framed = got
        if not isinstance(msg, dict):
            continue
        reply = handle(ctx, msg)
        if reply is not None:
            io.write_message(reply, framed)
