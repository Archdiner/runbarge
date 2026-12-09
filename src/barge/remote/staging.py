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
    parent = candidate.parent.resolve() if candidate.parent.exists() else candidate.parent
    if parent != base and base not in parent.parents:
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
        os.replace(dest, old)
    try:
        os.replace(stage, dest)
    except OSError:
        if old.exists():
            os.replace(old, dest)
        shutil.rmtree(stage, ignore_errors=True)
        raise
    if old.exists():
        if old.is_dir():
            shutil.rmtree(old)
        else:
            old.unlink()
