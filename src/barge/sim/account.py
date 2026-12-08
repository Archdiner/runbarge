from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from ..backends.base import BoxSpec, BoxStatus, Handle, Offer, OwnedDeployment
from ..errors import CloseFailed, Crash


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
    ):
        self.offers = offers or [
            Offer(provider="p1", gpu_model="cpu", usd_hr=0.1, raw={"gseq": 1, "oseq": 1})
        ]
        self.deployments: dict[str, SimDeployment] = {}
        self.seq = 0
        self.crash_after_create = crash_after_create
        self.fail_close = fail_close
        for _ in range(foreign):
            self.seq += 1
            self.deployments[f"f{self.seq}"] = SimDeployment(
                f"f{self.seq}", "other:run", "foreign", 0.0
            )

    def quote(self, spec: BoxSpec) -> list[Offer]:
        spec.validate()
        return list(self.offers)

    def create(self, spec: BoxSpec, offer: Offer | None = None) -> Handle:
        spec.validate()
        self.seq += 1
        dseq = f"d{self.seq}"
        chosen = offer or self.offers[0]
        self.deployments[dseq] = SimDeployment(dseq, spec.run_id, chosen.provider, chosen.usd_hr)
        if self.crash_after_create:
            self.crash_after_create -= 1
            raise Crash("simulated kill after create")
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
        intents: dict[str, dict[str, Any]],
    ) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {"closed": [], "foreign": []}
        now = time.time()
        for dep in self.deployments.values():
            if dep.state != "active" or not dep.run_id:
                continue
            if not dep.run_id.startswith(f"{installation_id}:"):
                out["foreign"].append(f"{dep.dseq}:{dep.run_id}")
                continue
            if dep.run_id in owned_run_ids:
                continue
            intent = intents.get(dep.run_id)
            if intent is None:
                out["foreign"].append(f"{dep.dseq}:{dep.run_id} (own install, no intent)")
                continue
            if now < float(intent.get("deadline") or 0):
                continue
            dep.state = "closed"
            out["closed"].append(dep.dseq)
        return out
