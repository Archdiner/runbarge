from __future__ import annotations

import time
from dataclasses import dataclass

from ..backends.base import (
    AttemptFailed,
    BoxSpec,
    BoxStatus,
    Handle,
    Offer,
    OnEvent,
    OwnedDeployment,
    Phase,
    Progress,
    ShouldStop,
)
from ..errors import Cancelled, CloseFailed, Crash, StartFailed


@dataclass
class SimDeployment:
    dseq: str
    run_id: str
    provider: str
    usd_hr: float
    state: str = "active"


class SimBackend:
    name = "sim"

    def __init__(
        self,
        offers: list[Offer] | None = None,
        crash_after_create: int = 0,
        fail_close: int = 0,
        foreign: int = 0,
        fail_starts: int = 0,
        hang: bool = False,
    ):
        self.offers = offers or [
            Offer(provider="p1", gpu_model="cpu", usd_hr=0.1, raw={"gseq": 1, "oseq": 1})
        ]
        self.deployments: dict[str, SimDeployment] = {}
        self.seq = 0
        self.crash_after_create = crash_after_create
        self.fail_close = fail_close
        self.fail_starts = fail_starts
        self.hang = hang
        self.hanging = False
        for _ in range(foreign):
            self.seq += 1
            self.deployments[f"f{self.seq}"] = SimDeployment(
                f"f{self.seq}", "other:run", "foreign", 0.0
            )

    def quote(self, spec: BoxSpec) -> list[Offer]:
        spec.validate()
        return list(self.offers)

    def create(
        self,
        spec: BoxSpec,
        offer: Offer | None = None,
        on_event: OnEvent | None = None,
        should_stop: ShouldStop | None = None,
    ) -> Handle:
        spec.validate()
        chosen = offer or self.offers[0]
        attempts = max(1, int(spec.retries) + 1)
        for _ in range(attempts):
            self.seq += 1
            dseq = f"d{self.seq}"
            self.deployments[dseq] = SimDeployment(
                dseq, spec.run_id, chosen.provider, chosen.usd_hr
            )
            emit = on_event or (lambda _event: None)
            emit(Progress(Phase.BIDDING, dseq=dseq))
            if self.crash_after_create:
                self.crash_after_create -= 1
                raise Crash("simulated kill after create")
            leased_at = time.time()
            emit(
                Progress(
                    Phase.LEASED,
                    dseq=dseq,
                    provider=chosen.provider,
                    gpu=chosen.gpu_model,
                    usd_hr=chosen.usd_hr,
                    uact=float(chosen.raw.get("uact", 0)),
                )
            )
            while self.hang:
                self.hanging = True
                if should_stop is not None and should_stop():
                    self.deployments[dseq].state = "closed"
                    raise Cancelled("stopped by barge down")
                time.sleep(0.01)
            if self.fail_starts:
                self.fail_starts -= 1
                self.deployments[dseq].state = "closed"
                emit(
                    AttemptFailed(
                        dseq=dseq,
                        provider=chosen.provider,
                        gpu=chosen.gpu_model,
                        usd_hr=chosen.usd_hr,
                        uact=0.0,
                        leased_at=leased_at,
                        closed_at=time.time(),
                        reason="simulated start failure",
                    )
                )
                continue
            break
        else:
            raise StartFailed(f"gave up after {attempts} attempts")
        return Handle(
            name=spec.name,
            backend=self.name,
            dseq=dseq,
            provider=chosen.provider,
            url="http://sim",
            token="token",
            usd_hr=chosen.usd_hr,
            created=time.time(),
            hours=spec.hours,
            gpu=chosen.gpu_model,
            persist=spec.persist,
            run_id=spec.run_id,
        )

    def status(self, h: Handle) -> BoxStatus:
        dep = self.deployments[h.dseq]
        return BoxStatus(
            state=dep.state,
            url=h.url,
            usd_hr=dep.usd_hr,
            spent_usd=0.0,
            age_h=0.0,
            restarts=0,
        )

    def close(self, owned: OwnedDeployment) -> None:
        dep = self.deployments.get(owned.dseq)
        if dep is None or dep.run_id != owned.run_id:
            raise CloseFailed("not owned by this run")
        if self.fail_close:
            self.fail_close -= 1
            raise CloseFailed("simulated close failure")
        dep.state = "closed"

    def funding(self) -> str | None:
        return None

    def deployment_state(self, dseq: str) -> str:
        dep = self.deployments.get(dseq)
        return dep.state if dep else "missing"

    def list_active(self) -> list[Handle]:
        return [
            Handle(
                name="",
                backend=self.name,
                dseq=dep.dseq,
                provider=dep.provider,
                url="",
                token="",
                usd_hr=dep.usd_hr,
                created=0.0,
                hours=0.0,
                gpu="cpu",
                run_id=dep.run_id,
            )
            for dep in self.deployments.values()
            if dep.state == "active"
        ]

    def reconcile(
        self,
        installation_id: str,
        owned_run_ids: set[str],
        orphans: set[str],
        apply: bool = True,
    ) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {"closed": [], "orphans": [], "foreign": []}
        for dep in self.deployments.values():
            if dep.state != "active" or not dep.run_id:
                continue
            if not dep.run_id.startswith(f"{installation_id}:"):
                out["foreign"].append(f"{dep.dseq}:{dep.run_id}")
                continue
            if dep.run_id in owned_run_ids:
                continue
            if dep.run_id not in orphans:
                out["foreign"].append(f"{dep.dseq}:{dep.run_id} (own install, not orphan)")
                continue
            if not apply:
                out["orphans"].append(dep.dseq)
                continue
            dep.state = "closed"
            out["closed"].append(dep.dseq)
        return out
