from __future__ import annotations

import hashlib
import hmac
import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ...akash.ops import DefinitiveError, TransientError
from ...akash.transport import Transport, raise_for_status
from ...kernel.budget import ExecutionBudget
from ...kernel.ids import BoxName, JobName, box_name, job_name
from ...kernel.outcome import (
    BoxUnreachable,
    BudgetExceeded,
    Failure,
    InvalidInput,
    Outcome,
)
from ...kernel.settings import EXPERIMENTAL_ENV, experimental_enabled
from ...store.files import write_json
from ..attach import attach
from ..env import WriteEnv
from . import jobs


class WebhookNotifier:
    """Best-effort HTTP webhook emitter with optional HMAC-SHA256 signatures.

    Webhooks are experimental and completely inert unless opted in via
    ``BARGE_EXPERIMENTAL=1`` or ``experimental=True``.
    """

    def __init__(
        self,
        transport: Transport,
        url: str,
        secret: str = "",
        *,
        experimental: bool | None = None,
    ) -> None:
        self.experimental = (
            experimental if experimental is not None else experimental_enabled(os.environ)
        )
        self.transport = transport
        if not self.experimental:
            self.url = ""
            self.secret = ""
        else:
            self.url = url.strip()
            self.secret = secret

    def notify(
        self,
        event: str,
        payload: Mapping[str, Any],
        timeout: float = 10.0,
    ) -> bool:
        """Send an event JSON payload via Transport, returning False on delivery error."""
        if not self.experimental or not self.url:
            return False
        body = json.dumps(
            {"event": event, "payload": dict(payload)},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self.secret:
            digest = hmac.new(
                self.secret.encode("utf-8"),
                body,
                hashlib.sha256,
            ).hexdigest()
            headers["X-Barge-Signature"] = f"sha256={digest}"
        try:
            resp = self.transport.send(
                "POST",
                self.url,
                timeout=timeout,
                headers=headers,
                data=body,
            )
            raise_for_status(resp, "webhook")
        except (TransientError, DefinitiveError):
            return False
        return True


def watcher_sdl(
    target_box: str,
    target_job: str,
    webhook_url: str,
    *,
    poll_s: float = 30.0,
    image: str = "python:3.12-slim",
) -> str:
    """Render an Akash SDL v2.0 manifest for a tiny CPU-only detached watcher."""
    box = box_name(target_box)
    job = job_name(target_job)
    url = webhook_url.strip()
    if not url or not (url.startswith("http://") or url.startswith("https://")):
        raise InvalidInput("webhook_url must start with http:// or https://")
    if poll_s <= 0:
        raise InvalidInput("poll_s must be above 0")
    img = image.strip()
    if not img:
        raise InvalidInput("image must not be empty")
    if "$(" in url or "$(" in img:
        raise InvalidInput("watcher SDL inputs must not contain '$('")

    script = (
        "exec python3 -c "
        "'import json, os, time; "
        'cfg = os.environ.get("BARGE_RUNTIME_CONFIG", "/w/watcher_runtime.json"); '
        'print("barge-watcher ready", cfg, os.environ.get("BARGE_WATCH_BOX"), flush=True); '
        'time.sleep(float(os.environ.get("BARGE_WATCH_POLL_S", "30")))\''
    )
    return f"""version: "2.0"
services:
  watcher:
    image: {img}
    command:
      - sh
      - -c
    args:
      - {json.dumps(script)}
    env:
      - {json.dumps(f"BARGE_WATCH_BOX={box}")}
      - {json.dumps(f"BARGE_WATCH_JOB={job}")}
      - {json.dumps(f"BARGE_WEBHOOK_URL={url}")}
      - {json.dumps(f"BARGE_WATCH_POLL_S={poll_s}")}
      - BARGE_RUNTIME_CONFIG=/w/watcher_runtime.json
profiles:
  compute:
    watcher:
      resources:
        cpu:
          units: 0.5
        memory:
          size: 512Mi
        storage:
          size: 1Gi
  placement:
    dcloud:
      pricing:
        watcher:
          denom: uact
          amount: 100
deployment:
  watcher:
    dcloud:
      profile: watcher
      count: 1
"""


def _status_path(env: WriteEnv, name: BoxName) -> Path:
    return env.root / f"watcher-{name}.json"


def _is_closed(env: WriteEnv, name: BoxName) -> bool:
    reader = env.reader()
    try:
        return reader.live_box(name) is None
    finally:
        reader.close()


def _emit(
    notifier: WebhookNotifier | None,
    events: list[dict[str, Any]],
    event: str,
    payload: Mapping[str, Any],
    now: float,
) -> None:
    delivered = notifier.notify(event, payload) if notifier is not None else False
    events.append({"event": event, "at": now, "delivered": delivered})


def _save_status(
    path: Path,
    *,
    name: BoxName,
    job: JobName,
    status: str,
    started_at: float,
    updated_at: float,
    finished_at: float | None,
    outcome_kind: str | None,
    exit_code: int | None,
    closed: bool,
    events: list[dict[str, Any]],
    error: str = "",
) -> None:
    write_json(
        path,
        {
            "box": str(name),
            "job": str(job),
            "status": status,
            "started_at": started_at,
            "updated_at": updated_at,
            "finished_at": finished_at,
            "outcome": outcome_kind,
            "exit_code": exit_code,
            "closed": closed,
            "events": events,
            "error": error,
        },
    )


def _finalize_failure(
    env: WriteEnv,
    status_path: Path,
    notifier: WebhookNotifier | None,
    events: list[dict[str, Any]],
    name: BoxName,
    job: JobName,
    started_at: float,
    *,
    status: str,
    event: str,
    exc: Failure,
) -> Outcome:
    finished_at = env.clock.now()
    closed = _is_closed(env, name)
    payload: dict[str, Any] = {
        "box": str(name),
        "job": str(job),
        "at": finished_at,
        "outcome": exc.kind.value,
        "message": exc.message,
        "closed": closed,
    }
    if "job_exit" in exc.data:
        payload["job_exit"] = exc.data["job_exit"]
    if "job_phase" in exc.data:
        payload["job_phase"] = exc.data["job_phase"]
    if "receipt" in exc.data:
        payload["receipt"] = exc.data["receipt"]
    _emit(notifier, events, event, payload, finished_at)
    raw_exit = exc.data.get("job_exit")
    exit_code = int(raw_exit) if isinstance(raw_exit, int) else None
    _save_status(
        status_path,
        name=name,
        job=job,
        status=status,
        started_at=started_at,
        updated_at=finished_at,
        finished_at=finished_at,
        outcome_kind=exc.kind.value,
        exit_code=exit_code,
        closed=closed,
        events=events,
        error=exc.message,
    )
    return exc.outcome()


def watch_detached(
    env: WriteEnv,
    name: BoxName,
    job: JobName,
    budget: ExecutionBudget,
    *,
    every: float = 10.0,
    unreachable_min: float = 20.0,
    webhook_url: str = "",
    webhook_secret: str = "",
    close_on_done: bool = True,
    experimental: bool | None = None,
) -> Outcome:
    """Watch a running job headlessly, emit webhook events, and persist status atomically."""
    enabled = experimental if experimental is not None else experimental_enabled(os.environ)
    if not enabled:
        raise InvalidInput(
            f"watch is experimental; pass --experimental or set {EXPERIMENTAL_ENV}=1"
        )
    try:
        attach(env, name)
    except Failure as exc:
        return exc.outcome()

    status_path = _status_path(env, name)
    notifier = (
        WebhookNotifier(env.transport, webhook_url, webhook_secret, experimental=True)
        if webhook_url.strip()
        else None
    )
    started_at = env.clock.now()
    events: list[dict[str, Any]] = []
    _emit(
        notifier,
        events,
        "started",
        {
            "box": str(name),
            "job": str(job),
            "at": started_at,
            "close_on_done": close_on_done,
        },
        started_at,
    )
    _save_status(
        status_path,
        name=name,
        job=job,
        status="watching",
        started_at=started_at,
        updated_at=started_at,
        finished_at=None,
        outcome_kind=None,
        exit_code=None,
        closed=False,
        events=events,
    )

    try:
        outcome = jobs.wait(env, name, job, [], close_on_done, every, unreachable_min, budget)
    except BudgetExceeded as exc:
        return _finalize_failure(
            env,
            status_path,
            notifier,
            events,
            name,
            job,
            started_at,
            status="budget_halted",
            event="budget_halted",
            exc=exc,
        )
    except BoxUnreachable as exc:
        return _finalize_failure(
            env,
            status_path,
            notifier,
            events,
            name,
            job,
            started_at,
            status="unreachable",
            event="unreachable",
            exc=exc,
        )
    except Failure as exc:
        return _finalize_failure(
            env,
            status_path,
            notifier,
            events,
            name,
            job,
            started_at,
            status="failed",
            event="failed",
            exc=exc,
        )

    finished_at = env.clock.now()
    closed = _is_closed(env, name)
    _emit(
        notifier,
        events,
        "completed",
        {
            "box": str(name),
            "job": str(job),
            "at": finished_at,
            "outcome": outcome.kind.value,
            "job_phase": outcome.data.get("job_phase"),
            "job_exit": outcome.data.get("job_exit"),
            "restarts": outcome.data.get("restarts"),
            "receipt": outcome.data.get("receipt"),
            "closed": closed,
        },
        finished_at,
    )
    raw_exit = outcome.data.get("job_exit")
    exit_code = int(raw_exit) if isinstance(raw_exit, int) else None
    _save_status(
        status_path,
        name=name,
        job=job,
        status="completed",
        started_at=started_at,
        updated_at=finished_at,
        finished_at=finished_at,
        outcome_kind=outcome.kind.value,
        exit_code=exit_code,
        closed=closed,
        events=events,
    )
    return outcome
