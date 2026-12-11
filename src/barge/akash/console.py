from __future__ import annotations

import datetime
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, TypeVar
from urllib.parse import urlencode

from ..kernel.accounting import runtime_limit_hours
from ..kernel.decisions import Offer
from ..kernel.ids import Dseq, dseq
from .ops import DefinitiveError, IdempotentOp, MutatingOp, TransientError
from .transport import Response, Transport, raise_for_status

API = "https://console-api.akash.network/v1"
PAGE = 100

T = TypeVar("T")


@dataclass(frozen=True)
class LeaseView:
    provider: str
    state: str
    uris: tuple[str, ...]
    available_replicas: int


@dataclass(frozen=True)
class DeploymentView:
    dseq: Dseq
    state: str
    leases: tuple[LeaseView, ...]
    sdl: str
    escrow_transferred_uact: float

    @property
    def closed(self) -> bool:
        return self.state == "closed"

    @property
    def uri(self) -> str | None:
        for lease in self.leases:
            if lease.uris:
                return lease.uris[0]
        return None

    @property
    def lease_closed(self) -> bool:
        return bool(self.leases) and all(lease.state == "closed" for lease in self.leases)

    @property
    def running_replicas(self) -> int:
        return sum(lease.available_replicas for lease in self.leases)


@dataclass(frozen=True)
class ActiveDeployment:
    dseq: Dseq
    provider: str


@dataclass(frozen=True)
class Bid:
    offer: Offer
    state: str


@dataclass(frozen=True)
class Spend:
    by_dseq: Mapping[str, float]
    by_day: Mapping[str, float]


class NotFoundOnConsole(Exception):
    pass


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def parse_deployment(raw: Any) -> DeploymentView:
    data = _dict(raw)
    dep = _dict(data.get("deployment"))
    ident = _dict(dep.get("id"))
    leases = []
    for lease in _list(data.get("leases")):
        lease_d = _dict(lease)
        uris: list[str] = []
        replicas = 0
        for svc in _dict(_dict(lease_d.get("status")).get("services")).values():
            svc_d = _dict(svc)
            uris.extend(str(u) for u in _list(svc_d.get("uris")))
            replicas += int(svc_d.get("available_replicas") or 0)
        leases.append(
            LeaseView(
                provider=str(_dict(lease_d.get("id")).get("provider") or ""),
                state=str(lease_d.get("state") or ""),
                uris=tuple(uris),
                available_replicas=replicas,
            )
        )
    escrow = _dict(_dict(data.get("escrow_account")).get("state"))
    transferred = sum(float(_dict(x).get("amount") or 0) for x in _list(escrow.get("transferred")))
    return DeploymentView(
        dseq=dseq(str(ident.get("dseq") or data.get("dseq") or "0")),
        state=str(dep.get("state") or "unknown"),
        leases=tuple(leases),
        sdl=str(_dict(data.get("consoleSettings")).get("sdl") or ""),
        escrow_transferred_uact=transferred,
    )


def _gpu_attribute(key: str) -> tuple[str, int | None]:
    parts = [part for part in str(key).split("/") if part]
    model = ""
    ram: int | None = None
    for index, part in enumerate(parts[:-1]):
        label = part.strip().lower()
        value = parts[index + 1].strip()
        if label == "model":
            model = value.lower()
        elif label == "ram":
            raw = value.lower()
            if raw.endswith("gi"):
                raw = raw[:-2]
            try:
                ram = int(raw)
            except ValueError:
                ram = None
    return model, ram


def parse_bids(raw: Any, usd_hr: Callable[[float], float]) -> list[Bid]:
    out = []
    for item in _list(raw):
        bid = _dict(_dict(item).get("bid"))
        ident = _dict(bid.get("id"))
        models: set[str] = set()
        rams: set[int] = set()
        for offer in _list(bid.get("resources_offer")):
            attributes = _dict(_dict(_dict(offer).get("resources")).get("gpu")).get("attributes")
            for attr in _list(attributes):
                model, ram = _gpu_attribute(str(_dict(attr).get("key") or ""))
                if model:
                    models.add(model)
                if ram is not None:
                    rams.add(ram)
        ram_gi = next(iter(rams)) if len(rams) == 1 else None
        uact = float(_dict(bid.get("price")).get("amount") or 0)
        out.append(
            Bid(
                Offer(
                    provider=str(ident.get("provider") or ""),
                    gpu_model=",".join(sorted(models)) or "cpu",
                    usd_hr=usd_hr(uact),
                    uact=uact,
                    gseq=int(ident.get("gseq") or 1),
                    oseq=int(ident.get("oseq") or 1),
                    ram_gi=ram_gi,
                ),
                str(bid.get("state") or ""),
            )
        )
    return sorted(out, key=lambda b: b.offer.usd_hr)


def parse_block_times(raw: Any) -> list[float]:
    rows = _list(raw) or _list(_dict(raw).get("data"))
    out = []
    for row in rows:
        stamp = _dict(row).get("datetime")
        if stamp:
            when = datetime.datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
            out.append(when.timestamp())
    return sorted(out)


class Console:
    def __init__(self, transport: Transport, key: str, base: str = API) -> None:
        self.transport = transport
        self.key = key
        self.base = base

    def _send(
        self, method: str, path: str, timeout: float, body: Any = None, what: str = ""
    ) -> Response:
        resp = self.transport.send(
            method,
            self.base + path,
            timeout=timeout,
            headers={"x-api-key": self.key, "Content-Type": "application/json"},
            json_body=body,
        )
        return raise_for_status(resp, what or f"{method} {path.split('?')[0]}")

    def _get(self, path: str) -> Callable[[float], Any]:
        def call(timeout: float) -> Any:
            return self._send("GET", path, timeout).json()

        return call

    def _read(self, name: str, path: str, parse: Callable[[Any], T]) -> IdempotentOp[T]:
        get = self._get(path)
        return IdempotentOp(name, lambda timeout: parse(get(timeout)))

    def deployment(self, which: Dseq) -> IdempotentOp[DeploymentView]:
        def call(timeout: float) -> DeploymentView:
            try:
                data = self._send("GET", f"/deployments/{which}", timeout).json()
            except DefinitiveError as exc:
                if exc.status == 404:
                    raise NotFoundOnConsole(which) from None
                raise
            return parse_deployment(_dict(data).get("data"))

        return IdempotentOp(f"GET deployment {which}", call)

    def active(self) -> IdempotentOp[list[ActiveDeployment]]:
        def call(timeout: float) -> list[ActiveDeployment]:
            out: list[ActiveDeployment] = []
            skip = 0
            while True:
                query = urlencode({"state": "active", "skip": skip, "limit": PAGE})
                data = _dict(
                    _dict(self._send("GET", f"/deployments?{query}", timeout).json()).get("data")
                )
                page = _list(data.get("deployments"))
                for item in page:
                    item_d = _dict(item)
                    dep = _dict(item_d.get("deployment")) or item_d
                    if dep.get("state") != "active":
                        continue
                    leases = _list(item_d.get("leases"))
                    provider = (
                        str(_dict(_dict(leases[0]).get("id")).get("provider") or "")
                        if leases
                        else ""
                    )
                    out.append(
                        ActiveDeployment(dseq(str(_dict(dep.get("id")).get("dseq"))), provider)
                    )
                if not _dict(data.get("pagination")).get("hasMore") or not page:
                    return out
                skip += len(page)

        return IdempotentOp("list active deployments", call)

    def bids(self, which: Dseq, usd_hr: Callable[[float], float]) -> IdempotentOp[list[Bid]]:
        return self._read(
            f"GET bids {which}",
            f"/bids?{urlencode({'dseq': which})}",
            lambda raw: parse_bids(_dict(raw).get("data"), usd_hr),
        )

    def block_times(self, limit: int) -> IdempotentOp[list[float]]:
        return self._read("GET blocks", f"/blocks?limit={int(limit)}", parse_block_times)

    def gpu_models(self) -> IdempotentOp[list[str]]:
        def parse(raw: Any) -> list[str]:
            details = _dict(_dict(_dict(raw).get("gpus")).get("details"))
            out: list[str] = []
            for entry in _list(details.get("nvidia")):
                model = str(_dict(entry).get("model") or "").strip().lower()
                if model and model not in out:
                    out.append(model)
            return out

        return self._read("GET gpu models", "/gpu", parse)

    def gpu_prices(self) -> IdempotentOp[dict[str, Any]]:
        return self._read("GET gpu prices", "/gpu-prices", _dict)

    def providers(self) -> IdempotentOp[list[dict[str, Any]]]:
        return self._read(
            "GET providers",
            "/providers",
            lambda raw: [item for item in _list(raw) if isinstance(item, dict)],
        )

    def spend(self, start: str, end: str) -> IdempotentOp[Spend]:
        def parse(raw: Any) -> Spend:
            data = _dict(_dict(raw).get("data"))
            by_dseq = {
                str(_dict(d).get("dseq")): round(float(_dict(d).get("consumedUsd") or 0), 6)
                for d in _list(data.get("deployments"))
            }
            by_day: dict[str, float] = {}
            for day in _list(data.get("days")):
                key = str(_dict(day).get("date"))
                by_day[key] = round(
                    by_day.get(key, 0.0) + float(_dict(day).get("consumedUsd") or 0), 6
                )
            return Spend(by_dseq, by_day)

        query = urlencode({"startDate": start, "endDate": end})
        return self._read("GET deployment spend", f"/deployment-spend?{query}", parse)

    def funding(self) -> IdempotentOp[str]:
        def call(timeout: float) -> str:
            me = _dict(self._send("GET", "/user/me", timeout).json())
            user = _dict(me.get("data") or me).get("id")
            if not user:
                return "unknown"
            query = urlencode({"userId": user})
            wallets = _list(
                _dict(self._send("GET", f"/wallets?{query}", timeout).json()).get("data")
            )
            if not wallets:
                return "unknown"
            return "trial" if _dict(wallets[0]).get("isTrialing") else "balance"

        return IdempotentOp("GET funding", call)

    def balance_usd(self) -> IdempotentOp[float]:
        return self._read(
            "GET balance",
            "/balances",
            lambda raw: float(_dict(_dict(raw).get("data")).get("total") or 0) / 1e6,
        )

    def trial_gpu_model(self) -> IdempotentOp[str | None]:
        def parse(raw: Any) -> str | None:
            for item in _list(_dict(raw).get("data")):
                entry = _dict(item)
                if int(entry.get("freeUnits") or 0) > 0:
                    model = str(entry.get("model") or "").strip()
                    if model:
                        return model
            return None

        return self._read("GET trial gpu availability", "/trial-gpu-availability", parse)

    def create_deployment(self, sdl: str, runtime_hours: float) -> MutatingOp[Dseq]:
        def call(timeout: float) -> Dseq:
            body = {"data": {"sdl": sdl, "runtimeLimitHours": runtime_limit_hours(runtime_hours)}}
            data = _dict(
                _dict(self._send("POST", "/deployments", timeout, body).json()).get("data")
            )
            raw = data.get("dseq")
            if raw is None:
                raise TransientError(200, "POST /deployments answered without a dseq")
            return dseq(str(raw))

        return MutatingOp("POST deployment", call)

    def create_lease(self, offer_dseq: Dseq, offer: Offer) -> MutatingOp[None]:
        def call(timeout: float) -> None:
            lease = {
                "dseq": offer_dseq,
                "gseq": offer.gseq,
                "oseq": offer.oseq,
                "provider": offer.provider,
            }
            self._send("POST", "/leases", timeout, {"leases": [lease]})

        return MutatingOp(f"POST lease {offer_dseq}", call)

    def close_deployment(self, which: Dseq) -> MutatingOp[None]:
        def call(timeout: float) -> None:
            try:
                self._send("DELETE", f"/deployments/{which}", timeout)
            except DefinitiveError as exc:
                if exc.status != 404:
                    raise

        return MutatingOp(f"DELETE deployment {which}", call)
