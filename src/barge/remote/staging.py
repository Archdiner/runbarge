from __future__ import annotations

import hashlib
import os
import secrets
import shutil
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from ..kernel.outcome import DownloadFailed, InvalidInput

PART = ".barge-part"


@dataclass(frozen=True)
class ContainedLocalPath:
    root: Path
    path: Path


def contained(root: Path, rel: str) -> ContainedLocalPath:
    base = root.resolve()
    parts = [p for p in rel.replace("\\", "/").split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        raise InvalidInput(f"{rel!r} would land outside {root}")
    candidate = base.joinpath(*parts)
    # Resolve even when the leaf parent does not exist yet: resolve() follows
    # every existing symlink ancestor, so root/link/new/deep escapes only if
    # the resolved path leaves base.
    resolved = candidate.resolve()
    if not resolved.is_relative_to(base):
        raise InvalidInput(f"{rel!r} would land outside {root}")
    if candidate.is_symlink():
        raise InvalidInput(f"{candidate} is a symlink; barge will not write through it")
    return ContainedLocalPath(base, candidate)


def local_target(raw: str) -> ContainedLocalPath:
    path = Path(raw).expanduser().absolute()
    if path.is_symlink():
        raise InvalidInput(f"{path} is a symlink; barge will not write through it")
    return ContainedLocalPath(path.parent, path)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


Fetch = Callable[[int, int], bytes]


def download(fetch: Fetch, size: int, want_sha: str, target: ContainedLocalPath, step: int) -> int:
    if target.path.is_dir():
        raise InvalidInput(f"{target.path} is a directory; pass a destination file path")
    target.path.parent.mkdir(parents=True, exist_ok=True)
    part = target.path.with_name(f".{target.path.name}{PART}.{secrets.token_hex(6)}")
    try:
        with part.open("wb") as fh:
            for offset in range(0, size, step):
                data = fetch(offset, min(step, size - offset))
                if len(data) != min(step, size - offset):
                    raise DownloadFailed(
                        f"short read for {target.path.name} at {offset}: {len(data)} bytes"
                    )
                fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        got = sha256_file(part)
        if got != want_sha:
            raise DownloadFailed(f"checksum mismatch for {target.path.name}")
        os.replace(part, target.path)
    finally:
        if part.exists():
            part.unlink()
    return size


@contextmanager
def staged_dir(dest: Path, token: str) -> Iterator[Path]:
    dest = dest.absolute()
    if dest.is_symlink():
        raise InvalidInput(f"{dest} is a symlink; barge will not replace it")
    resolved = dest.resolve()
    cwd = Path.cwd().resolve()
    home = Path.home().resolve()
    if resolved == Path("/") or resolved in (home, cwd) or resolved in cwd.parents:
        raise InvalidInput(
            f"{dest} is the filesystem root, home directory, or current directory/ancestor; "
            "pick a dedicated output folder"
        )
    stage = dest.with_name(f".{dest.name}.barge-get.{token}")
    old = dest.with_name(f".{dest.name}.barge-old.{token}")
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)
    try:
        yield stage
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    if dest.exists():
        try:
            os.replace(dest, old)
        except OSError:
            shutil.rmtree(stage, ignore_errors=True)
            raise
    try:
        os.replace(stage, dest)
    except OSError:
        if old.exists():
            os.replace(old, dest)
        shutil.rmtree(stage, ignore_errors=True)
        raise
    if old.is_symlink():
        old.unlink()
    elif old.is_dir():
        shutil.rmtree(old)
    elif old.exists():
        old.unlink()
