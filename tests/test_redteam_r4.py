from __future__ import annotations

import contextlib
import io as stdio
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fakes import world

from barge.kernel.outcome import InvalidInput
from barge.surfaces.cli import io as cli_io
from barge.surfaces.cli import main as cli_main
from barge.surfaces.handlers import Context
from barge.surfaces.mcp import server as mcp_server
from barge.workflows.write import account, durable, init_cmd


def _run_cli(argv: list[str], env_vars: dict[str, str]) -> tuple[int, str, str]:
    out, err = stdio.StringIO(), stdio.StringIO()
    with (
        patch.dict("os.environ", env_vars, clear=False),
        patch.object(cli_main, "update_notice", return_value=None),
        contextlib.redirect_stdout(out),
        contextlib.redirect_stderr(err),
    ):
        code = cli_main.main(argv)
    return code, out.getvalue(), err.getvalue()


def test_init_config_rejects_existing_directory_even_with_force(tmp_path: Path) -> None:
    """D-15: barge init --config-path <dir> --force returns invalid_input, not IsADirectoryError."""
    target_dir = tmp_path / "confdir"
    target_dir.mkdir()
    with pytest.raises(InvalidInput, match="is a directory"):
        init_cmd.init_config(target_dir, force=True)

    state_dir = tmp_path / "state"
    code, out, _ = _run_cli(
        ["--json", "init", "--config-path", str(target_dir), "--force"],
        {"BARGE_STATE_DIR": str(state_dir), "BARGE_NO_UPDATE_CHECK": "1"},
    )
    assert code == 2
    doc = json.loads(out)
    assert doc["outcome"] == "invalid_input"
    assert target_dir.is_dir()


def test_skill_install_rejects_existing_file_path(tmp_path: Path) -> None:
    """D-16: barge skill install --path <file> returns invalid_input, not NotADirectoryError."""
    plain = tmp_path / "plain.txt"
    plain.write_text("hello", encoding="utf-8")
    with pytest.raises(InvalidInput, match="not a directory"):
        account.skill_install(plain, force=False)

    state_dir = tmp_path / "state"
    code, out, _ = _run_cli(
        ["--json", "skill", "install", "--path", str(plain)],
        {"BARGE_STATE_DIR": str(state_dir), "BARGE_NO_UPDATE_CHECK": "1"},
    )
    assert code == 2
    doc = json.loads(out)
    assert doc["outcome"] == "invalid_input"
    assert plain.read_text(encoding="utf-8") == "hello"


def test_mcp_serve_handles_malformed_frames_and_bad_arguments() -> None:
    """D-17: MCP server emits JSON-RPC -32700 / -32602 errors instead of crashing."""
    with world() as w:
        ctx = Context(w.env, "AKASH_API_KEY", {}, lambda: "")
        replies: list[dict[str, Any]] = []

        def fake_write(doc: dict[str, Any], framed: bool) -> None:
            replies.append(doc)

        seq: list[Any] = [
            json.JSONDecodeError("bad json", "{oops", 1),
            ValueError("invalid literal for int() with base 10: 'x'"),
            (
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "ls", "arguments": "bad"},
                },
                False,
            ),
            ({"jsonrpc": "2.0", "id": 2, "method": "ping"}, False),
            None,
        ]
        it = iter(seq)

        def fake_read() -> Any:
            nxt = next(it)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt

        with (
            patch.object(cli_io, "read_message", side_effect=fake_read),
            patch.object(cli_io, "write_message", side_effect=fake_write),
        ):
            mcp_server.serve(ctx)

        assert len(replies) == 4
        assert replies[0]["error"]["code"] == -32700
        assert replies[1]["error"]["code"] == -32700
        assert replies[2]["id"] == 1
        assert replies[2]["error"]["code"] == -32602
        assert replies[3] == {"jsonrpc": "2.0", "id": 2, "result": {}}


def test_healthy_barge_init_honors_barge_config_env(tmp_path: Path) -> None:
    """D-18: healthy barge init writes to BARGE_CONFIG when --config-path is omitted."""
    custom = tmp_path / "custom" / "my.toml"
    state_dir = tmp_path / "state"
    code, out, _ = _run_cli(
        ["--json", "init"],
        {
            "BARGE_CONFIG": str(custom),
            "BARGE_STATE_DIR": str(state_dir),
            "BARGE_NO_UPDATE_CHECK": "1",
        },
    )
    assert code == 0
    doc = json.loads(out)
    assert doc["outcome"] == "ok"
    assert Path(doc["path"]) == custom
    assert custom.is_file()


def test_durable_parse_manifest_entries_rejects_reserved_names() -> None:
    """Lane C note: durable._parse_manifest_entries rejects reserved manifest.json payloads."""
    sha = "a" * 64
    with pytest.raises(InvalidInput, match="reserved"):
        durable._parse_manifest_entries({"manifest.json": sha})
    with pytest.raises(InvalidInput, match="reserved"):
        durable._parse_manifest_entries([{"rel_path": "MANIFEST.json", "size": 5, "sha256": sha}])
    with pytest.raises(InvalidInput, match="reserved"):
        durable._parse_manifest_entries({"latest.json": sha})
