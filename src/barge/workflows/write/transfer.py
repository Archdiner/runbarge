from __future__ import annotations

import posixpath
import secrets
from pathlib import Path
from typing import Any

from ...kernel.budget import ExecutionBudget
from ...kernel.ids import BoxName, rel_remote_dir, rel_remote_path
from ...kernel.outcome import DownloadFailed, InvalidInput, JobFailed, NotFound, Outcome, ok
from ...remote.client import AgentError
from ...remote.staging import (
    contained,
    local_target,
    staged_dir,
    staged_merge_into_cwd,
)
from ..attach import Attached, attach
from ..env import ReadEnv


def put(
    env: ReadEnv, name: BoxName, local: str, remote: str | None, budget: ExecutionBudget
) -> Outcome:
    box = attach(env, name)
    source = Path(local).expanduser()
    target = rel_remote_path(remote or source.name)
    size = box.client.put(source, target, budget)
    return ok({"path": target, "bytes": size}, f"put {target} {size} bytes, checksum ok")


def get_one(
    env: ReadEnv, box: Attached, remote: str, local: str | None, budget: ExecutionBudget
) -> dict[str, Any]:
    rel = rel_remote_dir(remote)
    info = box.client.stat(rel, budget)
    if info is None:
        raise NotFound(
            f"{remote} is not on {box.record.name}",
            [f"barge files {box.record.name}"],
        )
    if not info.get("isdir"):
        if local is not None:
            raw_dest = Path(local).expanduser()
            if (
                raw_dest.is_dir()
                and not raw_dest.is_symlink()
                and raw_dest.resolve() == Path.cwd().resolve()
                and raw_dest.resolve() not in (Path("/"), Path.home().resolve())
            ):
                target = contained(raw_dest, posixpath.basename(rel))
            else:
                target = local_target(local)
        else:
            target = local_target(posixpath.basename(rel))
        size = box.client.get_file(rel, int(info["size"]), target, budget)
        return {"path": str(target.path), "bytes": size, "files": 1}
    listing = box.client.listing(rel, budget)
    if listing.truncated:
        raise DownloadFailed(
            f"{remote} has {listing.total} files, more than one listing returns; nothing "
            "was downloaded. Fetch subfolders one at a time",
            [f"barge files {box.record.name} {remote}"],
        )
    dest = Path(local or (posixpath.basename(rel) or "w")).expanduser()
    resolved_dest = dest.resolve()
    cwd = Path.cwd().resolve()
    home = Path.home().resolve()
    use_cwd_merge = (
        not dest.is_symlink() and resolved_dest == cwd and resolved_dest not in (Path("/"), home)
    )
    total = 0
    try:
        ctx = (
            staged_merge_into_cwd(dest, secrets.token_hex(6))
            if use_cwd_merge
            else staged_dir(dest, secrets.token_hex(6))
        )
        with ctx as stage:
            for path, size in listing.entries:
                inside = posixpath.relpath(path, rel) if rel else path
                target = contained(stage, inside)
                total += box.client.get_file(rel_remote_path(path), size, target, budget)
    except (AgentError, InvalidInput) as exc:
        raise DownloadFailed(f"{remote}: {exc}; nothing was written to {dest}") from None
    return {"path": str(dest), "bytes": total, "files": len(listing.entries)}


def get(
    env: ReadEnv, name: BoxName, remote: str, local: str | None, budget: ExecutionBudget
) -> Outcome:
    box = attach(env, name)
    data = get_one(env, box, remote, local, budget)
    return ok(data, f"got {data['path']} {data['bytes']} bytes, checksum ok")


def sh(env: ReadEnv, name: BoxName, cmd: str, timeout_s: float, budget: ExecutionBudget) -> Outcome:
    box = attach(env, name)
    out = box.client.sh(cmd, timeout_s, budget)
    code = int(out.get("code", 1))
    data = {"code": code, "out": out.get("out", ""), "err": out.get("err", "")}
    if code != 0:
        raise JobFailed(f"command exited {code}", data={**data, "job_exit": code})
    return ok(data)
