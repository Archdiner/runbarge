from __future__ import annotations

import os
import secrets
import sys
import time
from dataclasses import dataclass, field
from typing import Any

from ..backends.base import (
    DEFAULT_GPU_MODELS,
    AttemptFailed,
    BoxSpec,
    BoxStatus,
    Event,
    Handle,
    OwnedDeployment,
    Phase,
)
from ..box.client import BoxClient
from ..config import Config, load_config
from ..errors import (
    BargeError,
    BoxError,
    Cancelled,
    CloseFailed,
    Crash,
    JobLost,
    SetupFailed,
    Unreachable,
)
from . import ledger as ledger_mod
from .decisions import JobOutcome, OutcomeKind, job_outcome
from .state import State


class Box:
    def __init__(
        self,
        name: str | None = None,
        *,
        backend=None,
        cfg: Config | None = None,
        spec: BoxSpec | None = None,
        gpu: str | list[str] | None = None,
        gpus: int = 1,
        cpu: float = 8.0,
        mem: str = "48Gi",
        disk: str = "60Gi",
        persist: str | None = None,
        image: str | None = None,
        setup: str = "",
        hours: float = 3.0,
        max_usd_hr: float = 1.0,
        max_uact: int | None = None,
        deny: str | list[str] | None = None,
        budget_usd: float | None = None,
        retries: int = 2,
        **_: Any,
    ):
        self.cfg = cfg or load_config()
        self.state = State(self.cfg)
        self.name = name or ("box-" + secrets.token_hex(4))
        self._backend = backend
        self.handle: Handle | None = None
        self.client: BoxClient | None = None
        self._closed = False
        self._opened = False
        self._t0 = 0.0
        self.restarts = 0
        self.last_cost = 0.0
        self.outputs: list[str] = []
        self.receipt: dict[str, Any] = {}
        self._lock_fd: int | None = None
        self._name_fd: int | None = None

        if spec is None:
            models = spec_models(gpu)
            deny_list = _as_list(deny)
            spec = BoxSpec(
                gpu_models=models,
                gpus=gpus,
                cpu=cpu,
                mem=mem,
                disk=disk,
                persist=persist,
                image=image or BoxSpec.image,
                setup=setup,
                hours=hours,
                max_usd_hr=max_usd_hr,
                max_uact=max_uact,
                deny_providers=deny_list,
                budget_usd=budget_usd,
                retries=retries,
                name=self.name,
            )
        spec.name = self.name
        spec.validate()
        self.spec = spec

    @property
    def backend(self):
        if self._backend is None:
            from ..backends.akash import AkashBackend

            self._backend = AkashBackend(self.cfg)
        return self._backend

    def open(self) -> Box:
        if self._opened:
            return self
        if self.state.exists(self.name):
            data = self.state.load(self.name)
            if not data.get("closed"):
                if not data.get("url"):
                    raise BargeError(
                        f"box {self.name} was left mid-start; `barge down {self.name}` "
                        "closes it now"
                    )
                self.handle = Handle.from_dict(data)
                try:
                    live = self.backend.status(self.handle).state
                except Exception:
                    live = "gone"
                if live in ("closed", "missing", "gone"):
                    self.state.close(
                        self.name, closed=time.time(), note="deployment ended on Akash"
                    )
                    self.handle = None
                else:
                    self.client = BoxClient(self.handle.url, self.handle.token)
                    self.restarts = int(data.get("restarts", 0))
                    self._opened = True
                    return self

        self._name_fd = self.state.acquire_name_lock(self.name)
        if self._name_fd is None:
            raise BargeError(f"another barge process is opening {self.name}; run `barge ls`")
        self._t0 = time.time()
        run_id = f"{self.cfg.installation_id}:{secrets.token_hex(8)}"
        self.spec.run_id = run_id
        self.state.write_intent(
            run_id,
            {
                "run_id": run_id,
                "name": self.name,
                "created": self._t0,
                "deadline": self._t0 + self.spec.hours * 3600,
                "phase": "creating",
                "pid": os.getpid(),
                "proc_start": self.state.proc_start(os.getpid()),
                "spec": self.spec.to_dict(),
            },
        )
        self._lock_fd = self.state.acquire_lock(run_id)
        if self._lock_fd is None:
            raise BargeError("another barge process holds this run")
        self.state.save(
            self.name,
            {
                "name": self.name,
                "backend": getattr(self.backend, "name", "akash"),
                "phase": Phase.CREATING.value,
                "run_id": run_id,
                "dseq": "",
                "provider": "",
                "url": "",
                "token": "",
                "usd_hr": 0.0,
                "created": self._t0,
                "hours": self.spec.hours,
                "gpu": "",
                "persist": self.spec.persist,
                "restarts": 0,
                "pid": os.getpid(),
                "spec": self.spec.to_dict(),
            },
        )
        self._release_name()

        try:
            self.reconcile()
            handle = self.backend.create(
                self.spec, on_event=self._on_event, should_stop=self._stop_requested
            )
        except (Crash, CloseFailed, Cancelled):
            self.state.release_lock(self._lock_fd)
            self._lock_fd = None
            raise
        except Exception as exc:
            self.state.release_lock(self._lock_fd)
            self._lock_fd = None
            self._untrack(f"start failed: {type(exc).__name__}")
            self.state.close_intent(run_id, type(exc).__name__)
            self._ledger(
                kind="box",
                dseq="",
                provider="",
                gpu=(self.spec.gpu_models[0] if self.spec.gpus else "cpu"),
                usd_hr=0.0,
                created=self._t0,
                closed=time.time(),
                cost=0.0,
                start_failed=True,
                note=f"start failed: {type(exc).__name__}",
            )
            raise
        handle.run_id = run_id
        handle.ready_after_s = round(time.time() - self._t0, 1)
        self.handle = handle
        self.client = BoxClient(handle.url, handle.token)
        self.state.update_intent(run_id, dseq=handle.dseq, phase="open")
        record = self.state.load(self.name) if self.state.exists(self.name) else {}
        self.state.save(
            self.name,
            {
                **record,
                **handle.to_dict(),
                "phase": Phase.OPEN.value,
                "restarts": 0,
                "spec": self.spec.to_dict(),
            },
        )
        self._say(f"ready after {_clock(handle.ready_after_s)}")
        if self.spec.setup:
            self._wait_setup()
        self._opened = True
        return self

    def __enter__(self) -> Box:
        return self.open()

    def _wait_setup(self, every: float = 5.0) -> None:
        assert self.client is not None
        last = 0.0
        while True:
            info = self.client.job("setup", tail=2000)
            if info.get("unknown"):
                return
            if not info.get("running"):
                code = info.get("exit")
                if code == 0:
                    log = str(info.get("log") or "").strip()
                    self._say("setup finished")
                    if log:
                        tail = "\n".join(log.splitlines()[-10:])
                        self._say(f"setup output, last 10 lines:\n{tail}")
                    return
                self.close(exit_code=int(code or 1), note="setup failed")
                raise SetupFailed(
                    f"--setup exited {code}; the box is closed. Last output:\n"
                    f"{info.get('log', '').strip()[-1500:]}"
                )
            if time.time() - last > 30:
                self._say(f"running setup ({info.get('elapsed', 0)}s)")
                last = time.time()
            time.sleep(every)

    def _record(self) -> dict[str, Any]:
        return self.state.load(self.name)

    def _on_event(self, event: Event) -> None:
        if isinstance(event, AttemptFailed):
            cost = round(event.usd_hr * max(0.0, event.closed_at - event.leased_at) / 3600, 4)
            self._ledger(
                kind="attempt",
                dseq=event.dseq,
                provider=event.provider,
                gpu=event.gpu,
                usd_hr=event.usd_hr,
                uact=event.uact,
                created=event.leased_at,
                closed=event.closed_at,
                cost=cost,
                start_failed=True,
                note=event.reason,
                cause=event.cause,
            )
            self._say(f"attempt failed and closed: {event.reason}. Billed about ${cost:.4f}")
            return
        if event.phase is Phase.CREATING:
            self._say(event.note)
            return
        record = self._record()
        record["phase"] = event.phase.value
        record["dseq"] = event.dseq or record.get("dseq", "")
        if event.phase is Phase.BIDDING:
            for key in ("provider", "gpu", "leased_at"):
                record.pop(key, None)
            record["usd_hr"] = 0.0
            self.state.update(self.name, clear=("provider", "gpu", "leased_at"), **record)
            self._say(f"deployment {event.dseq} created, collecting offers")
            return
        if event.phase is Phase.LEASED:
            record.update(
                provider=event.provider,
                gpu=event.gpu,
                usd_hr=round(event.usd_hr, 4),
                uact=event.uact,
                leased_at=time.time(),
            )
            self.state.update(self.name, **record)
            why = f". {event.note}" if event.note else ""
            self._say(
                f"leased {event.provider} {event.gpu} at ${event.usd_hr:.2f}/h"
                f" ({event.uact:g} uact/block){why}"
            )
            return
        self.state.update(self.name, **record)
        leased = float(record.get("leased_at") or 0)
        spent = float(record.get("usd_hr") or 0) * max(0.0, time.time() - leased) / 3600
        self._say(f"{event.phase.value}: {event.note}, ${spent:.4f} so far")

    def _say(self, text: str) -> None:
        elapsed = time.time() - self._t0 if self._t0 else 0.0
        print(f"[{_clock(elapsed)}] {self.name}: {text}", file=sys.stderr, flush=True)

    def _stop_requested(self) -> bool:
        if not self.state.exists(self.name):
            return False
        return bool(self.state.load(self.name).get("cancel"))
        data = self.state.load(self.name)
        return bool(data.get("cancel") or data.get("closed"))

    def _ledger(
        self,
        *,
        kind: str,
        dseq: str,
        provider: str,
        gpu: str | None,
        usd_hr: float,
        created: float,
        closed: float,
        cost: float,
        start_failed: bool,
        note: str,
        uact: float = 0.0,
        ready_after_s: float = 0.0,
        boot_s: float | None = None,
        restarts: int = 0,
        exit_code: int | None = None,
        escrow: float | None = None,
        cause: str | None = None,
    ) -> None:
        ledger_mod.append(
            self.cfg.ledger_path,
            {
                "kind": kind,
                "id": self.name,
                "backend": getattr(self.backend, "name", "akash"),
                "dseq": dseq,
                "provider": provider,
                "gpu": gpu,
                "image": self.spec.image,
                "usd_hr": usd_hr,
                "uact": uact,
                "created": created,
                "ready_after_s": ready_after_s,
                "boot_s": boot_s,
                "restarts": restarts,
                "start_failed": start_failed,
                "closed": closed,
                "est_cost_usd": cost,
                "escrow_transferred_act": escrow,
                "exit": exit_code,
                "note": note,
                "cause": cause,
            },
        )

    @classmethod
    def stop_starting(cls, name: str, *, cfg: Config | None = None, backend=None) -> dict[str, Any]:
        cfg = cfg or load_config()
        state = State(cfg)
        data = state.load(name)
        if data.get("closed"):
            return {"box": name, "closed": True, "already": True, "cost_usd": 0.0}
        state.update(name, cancel=time.time())
        spec = BoxSpec.from_dict(data.get("spec") or {})
        box = cls(name=name, cfg=cfg, backend=backend, spec=spec)
        dseq = str(data.get("dseq") or "")
        run_id = str(data.get("run_id") or "")
        if dseq:
            box.backend.close(
                OwnedDeployment(
                    backend=str(data.get("backend") or box.backend.name),
                    run_id=run_id,
                    dseq=dseq,
                    provider=str(data.get("provider") or ""),
                )
            )
        closed = time.time()
        leased = float(data.get("leased_at") or 0)
        cost = (
            round(float(data.get("usd_hr") or 0) * max(0.0, closed - leased) / 3600, 4)
            if leased
            else 0.0
        )
        state.close(name, closed=closed, note="closed while starting", est_cost_usd=cost)
        if run_id:
            state.close_intent(run_id, "down while starting")
        if dseq:
            box._ledger(
                kind="box",
                dseq=dseq,
                provider=str(data.get("provider") or ""),
                gpu=str(data.get("gpu") or ""),
                usd_hr=float(data.get("usd_hr") or 0),
                uact=float(data.get("uact") or 0),
                created=leased or float(data.get("created") or closed),
                closed=closed,
                cost=cost,
                start_failed=True,
                note="closed while starting",
            )
        return {
            "box": name,
            "closed": True,
            "dseq": dseq,
            "phase": data.get("phase", "creating"),
            "cost_usd": cost,
        }

    @classmethod
    def attach(cls, name: str, *, cfg: Config | None = None, backend=None) -> Box:
        cfg = cfg or load_config()
        data = State(cfg).load(name)
        spec = BoxSpec.from_dict(data.get("spec") or {})
        spec.name = name
        box = cls(name=name, cfg=cfg, backend=backend, spec=spec)
        if not data.get("url"):
            if not data.get("closed"):
                raise BargeError(f"box {name} is still starting; run `barge ls` again")
            box.handle = Handle(
                name=name,
                backend=str(data.get("backend") or "akash"),
                dseq=str(data.get("dseq") or ""),
                provider=str(data.get("provider") or ""),
                url="",
                token="",
                usd_hr=float(data.get("usd_hr") or 0),
                created=float(data.get("created") or 0),
                hours=float(data.get("hours") or 0),
                gpu=str(data.get("gpu") or ""),
                persist=data.get("persist"),
                run_id=str(data.get("run_id") or ""),
            )
            box.restarts = int(data.get("restarts", 0))
            box._opened = True
            box._closed = True
            return box
        box.handle = Handle.from_dict(data)
        assert box.handle is not None
        box.client = BoxClient(box.handle.url, box.handle.token)
        box.restarts = int(data.get("restarts", 0))
        box._opened = True
        return box

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close(exit_code=1 if exc_type else 0)

    def _release_name(self) -> None:
        if self._name_fd is not None:
            try:
                import fcntl

                fcntl.flock(self._name_fd, fcntl.LOCK_UN)
            finally:
                import os

                os.close(self._name_fd)
                self._name_fd = None

    def close(self, exit_code: int | None = None, note: str = "") -> None:
        self._release_name()
        if self._closed or not self.handle:
            self.state.release_lock(self._lock_fd)
            self._lock_fd = None
            self._closed = True
            return
        self.state.release_lock(self._lock_fd)
        self._lock_fd = None
        status = None
        try:
            status = self.backend.status(self.handle)
        except Exception:
            pass
        owned = OwnedDeployment(
            backend=self.handle.backend,
            run_id=self.handle.run_id,
            dseq=self.handle.dseq,
            provider=self.handle.provider,
        )
        try:
            self.backend.close(owned)
        except CloseFailed:
            raise
        self._closed = True
        closed = time.time()
        end = min(closed, self.handle.created + self.handle.hours * 3600)
        elapsed_h = max(0.0, end - self.handle.created) / 3600
        est = round(self.handle.usd_hr * elapsed_h, 4)
        self.last_cost = est
        record = self.state.load(self.name) if self.state.exists(self.name) else {}
        leased = float(record.get("leased_at") or 0)
        ready_at = self.handle.created + self.handle.ready_after_s
        self._ledger(
            kind="box",
            dseq=self.handle.dseq,
            provider=self.handle.provider,
            gpu=self.handle.gpu,
            usd_hr=self.handle.usd_hr,
            uact=float(record.get("uact") or 0),
            created=self.handle.created,
            ready_after_s=self.handle.ready_after_s,
            boot_s=round(ready_at - leased, 1) if leased else None,
            restarts=self.restarts,
            closed=closed,
            cost=est,
            start_failed=False,
            exit_code=exit_code,
            escrow=(status.escrow_transferred_act if status else None),
            note=note,
        )
        self.state.close(
            self.name,
            closed=closed,
            restarts=self.restarts,
            est_cost_usd=est,
            exit=exit_code,
        )
        if self.handle.run_id:
            self.state.close_intent(self.handle.run_id, "closed")
        active = None
        try:
            active = len(self.backend.list_active())
        except Exception:
            pass
        ours_open = sum(1 for data in self.state.all() if not data.get("closed"))
        funding = None
        try:
            funding = self.backend.funding()
        except Exception:
            pass
        self.receipt = {
            "box": self.name,
            "gpu": self.handle.gpu,
            "provider": self.handle.provider,
            "usd_hr": self.handle.usd_hr,
            "wall_s": round(closed - self.handle.created, 1),
            "cost_usd": est,
            "restarts": self.restarts,
            "uact_per_block": float(record.get("uact") or 0),
            "block_seconds": self.cfg.block_seconds,
            "funding": funding or "unknown",
            "outputs": list(self.outputs),
            "account_active": active,
            "ours_open": ours_open,
        }

    def _untrack(self, note: str) -> None:
        if not self.state.exists(self.name):
            return
        data = self.state.load(self.name)
        if not data.get("closed"):
            self.state.close(self.name, closed=time.time(), note=note)

    def reconcile(self, apply: bool = True) -> dict[str, list[str]]:
        owned = {
            str(data.get("run_id"))
            for data in self.state.all()
            if not data.get("closed") and data.get("url") and data.get("run_id")
        }
        intents = {
            str(data.get("run_id")): data
            for data in self.state.intents()
            if not data.get("closed") and data.get("run_id")
        }
        now = time.time()
        for data in self.state.all():
            if data.get("closed") or data.get("url"):
                continue
            if now < float(data.get("created") or 0) + self.cfg.orphan_grace_s:
                continue
            stale = str(data.get("name") or "")
            run_id = str(data.get("run_id") or "")
            if stale and not (run_id and self.state.lock_held(run_id)):
                self.state.close(stale, closed=now, note="start never finished")
        orphans: set[str] = set()
        for run_id, intent in intents.items():
            if run_id in owned or self.state.lock_held(run_id):
                continue
            if now < float(intent.get("created") or 0) + self.cfg.orphan_grace_s:
                continue
            name = str(intent.get("name") or "")
            if (
                intent.get("phase") == "open"
                and name
                and self.state.exists(name)
                and not self.state.load(name).get("closed")
            ):
                continue
            orphans.add(run_id)
        return self.backend.reconcile(self.cfg.installation_id, owned, orphans, apply=apply)

    def down(self, exit_code: int | None = None) -> None:
        self.close(exit_code=exit_code, note="down")

    def put(self, local: str, remote: str | None = None) -> int:
        self._need()
        remote = remote or os.path.basename(local)
        return self.client.put(local, remote)

    def get(self, remote: str, local: str | None = None) -> int:
        self._need()
        try:
            info = self.client.stat(remote)
        except BoxError as exc:
            if exc.status != 404:
                raise
            raise BargeError(
                f"{remote} is not on {self.name}; run `barge files {self.name}` to list files"
            ) from None
        if info.get("isdir"):
            base = local or os.path.basename(remote.rstrip("/"))
            total = 0
            for rel, _size in self.client.files(remote):
                dest = os.path.join(base, os.path.relpath(rel, remote.rstrip("/")))
                total += self.client.get(rel, dest)
            return total
        local = local or os.path.basename(remote)
        return self.client.get(remote, local)

    def run(self, name: str, cmd: str, resume: bool = False) -> Job:
        self._need()
        out = self.client.run(name, cmd, resume=resume)
        if out.get("error"):
            raise RuntimeError(out["error"])
        return Job(self, name)

    def sh(self, cmd: str, timeout: float = 50.0) -> dict:
        self._need()
        return self.client.sh(cmd, timeout)

    def job(self, name: str, tail: int = 4000) -> dict:
        self._need()
        return self.client.job(name, tail)

    def jobs(self) -> dict:
        self._need()
        return self.client.jobs()

    def kill(self, name: str) -> dict:
        self._need()
        return self.client.kill(name)

    def files(self, path: str = "") -> list:
        self._need()
        return self.client.files(path)

    def health(self) -> dict:
        self._need()
        return self.client.health()

    def check_boot(self) -> dict:
        self._need()
        health = self.client.health()
        data = self.state.load(self.name)
        old = data.get("boot_id")
        if old and health.get("boot_id") != old:
            self.restarts += 1
            self.state.update(self.name, restarts=self.restarts, boot_id=health["boot_id"])
            kept = (
                "persistent volume kept /w"
                if self.handle.persist
                else "no persistent volume, /w was wiped"
            )
            print(
                f"!! container restarted (boot {health.get('boots')}, "
                f"up {health.get('uptime')}s). {kept}",
                file=sys.stderr,
            )
        return health

    def status(self) -> BoxStatus:
        if self._closed:
            data = self.state.load(self.name)
            closed = float(data.get("closed") or time.time())
            created = float(data.get("created") or closed)
            return BoxStatus(
                state="closed",
                url=str(data.get("url") or ""),
                usd_hr=float(data.get("usd_hr") or 0),
                spent_usd=float(data.get("est_cost_usd") or 0),
                age_h=round(max(0.0, closed - created) / 3600, 3),
                restarts=self.restarts,
                extra={"note": str(data.get("note") or "")},
            )
        self._need()
        return self.backend.status(self.handle)

    def cost(self) -> dict:
        st = self.status()
        return {
            "dseq": self.handle.dseq,
            "state": st.state,
            "url": self.handle.url,
            "gpu": self.handle.gpu,
            "usd_hr": self.handle.usd_hr,
            "hours_limit": self.handle.hours,
            "age_h": st.age_h,
            "est_spent_usd": st.spent_usd,
            "escrow_transferred_act": st.escrow_transferred_act,
            "restarts": self.restarts,
            "note": "deposits are escrow, unspent funds return on close",
        }

    def _need(self) -> None:
        if not self._opened:
            raise RuntimeError("box is not open; use Box.open() or a with block")
        if self.client is None:
            raise RuntimeError("box has no client")
        assert self.handle is not None


class Job:
    def __init__(self, box: Box, name: str):
        self.box = box
        self.name = name

    def status(self, tail: int = 4000) -> dict:
        return self.box.job(self.name, tail)

    def outcome(self, tail: int = 600) -> JobOutcome:
        return job_outcome(self.status(tail))

    def logs(self, tail: int = 4000) -> str:
        return self.status(tail).get("log", "")

    def wait(
        self,
        *,
        get: list[str] | None = None,
        down: bool = False,
        every: float = 60.0,
        unreachable_min: float = 20.0,
    ) -> int:
        deadline = time.time() + unreachable_min * 60
        rc = 1
        while True:
            try:
                self.box.check_boot()
                info = self.box.job(self.name, tail=600)
                deadline = time.time() + unreachable_min * 60
            except Exception as exc:
                if time.time() > deadline:
                    print(
                        f"box unreachable for {unreachable_min} min ({exc})",
                        file=sys.stderr,
                    )
                    rc = Unreachable.exit_code
                    break
                time.sleep(every)
                continue

            if info.get("unknown") or info.get("lost"):
                print("job is gone, most likely the container restarted", file=sys.stderr)
                rc = JobLost.exit_code
                break
            outcome = job_outcome(info)
            if outcome.kind is not OutcomeKind.RUNNING:
                if outcome.kind is OutcomeKind.FAILED:
                    print(
                        f"job {self.name} failed with exit {outcome.code}",
                        file=sys.stderr,
                    )
                print(info.get("log", ""), file=sys.stderr)
                rc = outcome.code
                break
            time.sleep(every)

        for spec in get or []:
            remote, _, local = spec.partition(":")
            try:
                n = self.box.get(remote, local or None)
                self.box.outputs.append(local or remote)
                print(f"got {local or remote} {n} bytes, checksum ok", file=sys.stderr)
            except BaseException as exc:
                print(f"could not get {remote}: {exc}", file=sys.stderr)
                rc = rc or 1

        if down:
            self.box.down(exit_code=rc)
        return rc


@dataclass
class Result:
    exit: int
    name: str
    job: str
    cost_usd: float = 0.0
    outputs: list[str] = field(default_factory=list)


def run(
    cmd: str,
    *,
    gpu: str | list[str] | None = None,
    put: list[str] | None = None,
    get: list[str] | None = None,
    resume: bool = False,
    name: str | None = None,
    **kwargs: Any,
) -> Result:
    with Box(name=name, gpu=gpu, **kwargs) as box:
        for pair in put or []:
            local, _, remote = pair.partition(":")
            box.put(local, remote or None)
        job = box.run("job", cmd, resume=resume)
        rc = job.wait(get=get, down=True)
        cost = float(box.last_cost)
    return Result(exit=rc, name=box.name, job=job.name, cost_usd=cost, outputs=get or [])


def _clock(seconds: float) -> str:
    seconds = max(0, int(seconds))
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


def spec_models(gpu: str | list[str] | None) -> list[str]:
    if gpu is None:
        return list(DEFAULT_GPU_MODELS)
    if isinstance(gpu, str):
        if gpu.strip().lower() == "any":
            return ["any"]
        return [x.strip() for x in gpu.split(",") if x.strip()]
    return list(gpu)


def _as_list(value: str | list[str] | None) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [x.strip() for x in value.split(",") if x.strip()]
    return list(value)
