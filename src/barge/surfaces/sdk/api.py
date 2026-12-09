from __future__ import annotations

import secrets
from collections.abc import Callable
from types import TracebackType
from typing import Any

from ...kernel.ids import BoxName, box_name, job_name
from ...kernel.outcome import Outcome
from ...kernel.spec import BoxSpec
from ...workflows.env import WriteEnv
from ...workflows.read import boxes, remote
from ...workflows.write import down, fleet, jobs, transfer, up
from ..bootstrap import make_env

HOUR_S = 3600.0


def _quiet(_: str) -> None:
    return None


class Job:
    def __init__(self, box: Box, name: str) -> None:
        self.box = box
        self.name = job_name(name)

    def status(self, tail: int = 4000) -> dict[str, Any]:
        env = self.box.env
        return dict(remote.job(env, self.box.name, self.name, tail, env.budget(120)).data)

    def logs(self, tail: int = 4000) -> str:
        return str(self.status(tail).get("log") or "")

    def kill(self) -> dict[str, Any]:
        env = self.box.env
        return dict(jobs.kill(env, self.box.name, self.name, env.budget(120)).data)

    def wait(
        self,
        gets: list[str] | None = None,
        close: bool = False,
        every: float = 30.0,
        unreachable_min: float = 20.0,
        timeout_s: float = 30 * 86400,
    ) -> Outcome:
        env = self.box.env
        return jobs.wait(
            env,
            self.box.name,
            self.name,
            gets or [],
            close,
            every,
            unreachable_min,
            env.budget(timeout_s),
        )


class Box:
    def __init__(
        self,
        name: str,
        spec: BoxSpec | None = None,
        *,
        env: WriteEnv | None = None,
        say: Callable[[str], None] = _quiet,
    ) -> None:
        self.name: BoxName = box_name(name)
        self.spec = spec
        self.env = env if env is not None else make_env(say)[0]

    def open(self) -> Box:
        if self.spec is None:
            raise ValueError("Box.open needs a BoxSpec; use Box(name) alone to attach")
        up.start_box(
            self.env, self.name, self.spec, self.env.budget(self.spec.hours * HOUR_S + 600)
        )
        return self

    def __enter__(self) -> Box:
        return self.open() if self.spec is not None else self

    def __exit__(
        self, kind: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        if self.spec is not None:
            self.close()

    def close(self) -> Outcome:
        return down.down(self.env, self.name, self.env.budget(900))

    def put(self, local: str, remote_path: str | None = None) -> dict[str, Any]:
        return dict(
            transfer.put(self.env, self.name, local, remote_path, self.env.budget(6 * HOUR_S)).data
        )

    def get(self, remote_path: str, local: str | None = None) -> dict[str, Any]:
        return dict(
            transfer.get(self.env, self.name, remote_path, local, self.env.budget(6 * HOUR_S)).data
        )

    def sh(self, cmd: str, timeout: float = 50.0) -> dict[str, Any]:
        return dict(
            transfer.sh(self.env, self.name, cmd, timeout, self.env.budget(timeout + 120)).data
        )

    def run(self, name: str, cmd: str, resume: bool = False) -> Job:
        jobs.exec_job(self.env, self.name, job_name(name), cmd, resume, self.env.budget(300))
        return Job(self, name)

    def files(self, path: str = "") -> dict[str, Any]:
        return dict(remote.files(self.env, self.name, path, self.env.budget(120)).data)

    def status(self) -> dict[str, Any]:
        return dict(boxes.status(self.env, self.name, self.env.budget(120)).data)

    def cost(self) -> dict[str, Any]:
        return dict(boxes.cost(self.env, self.name, self.env.budget(120)).data)


def run(
    spec: BoxSpec,
    cmd: str,
    *,
    puts: list[str] | None = None,
    gets: list[str] | None = None,
    name: str | None = None,
    resume: bool = False,
    every: float = 30.0,
    env: WriteEnv | None = None,
    say: Callable[[str], None] = _quiet,
) -> Outcome:
    env = env if env is not None else make_env(say)[0]
    box = box_name(name or "run-" + secrets.token_hex(4))
    return fleet.run(
        env,
        box,
        spec,
        puts or [],
        cmd,
        gets or [],
        resume,
        every,
        20.0,
        env.budget(spec.hours * HOUR_S + 600),
    )
