"""Akash backend: Console API, SDL, bids, leases, ingress readiness.

Everything here is HTTP on 443. The provider gateway (8443, WebSockets) is
never used, because a sandboxed agent cannot reach it.
"""

from __future__ import annotations

import base64
import json
import os
import secrets
import time
from pathlib import Path

import requests

from ..config import Config
from ..core.pricing import uact_for_usd_hr, usd_hr as to_usd_hr
from ..errors import AkashError, NoBid, StartFailed
from .base import BoxSpec, BoxStatus, Handle, Offer

API = "https://console-api.akash.network/v1"
UA = {"User-Agent": "skygpu/0.1"}
AGENT = Path(__file__).resolve().parents[1] / "box" / "agent.py"


class AkashBackend:
    name = "akash"

    def __init__(self, cfg: Config, api_key: str | None = None):
        self.cfg = cfg
        self.key = api_key or cfg.api_key
        if not self.key:
            raise AkashError(401, "AKASH_API_KEY is not set")

    # ---- transport -----------------------------------------------------

    def api(self, method: str, path: str, **kw) -> dict:
        headers = {"x-api-key": self.key, "Content-Type": "application/json", **UA}
        last = None
        for attempt in range(4):
            try:
                resp = requests.request(method, API + path, headers=headers, timeout=120, **kw)
            except requests.RequestException as exc:
                last = exc
                if attempt == 3:
                    raise AkashError(0, f"network: {exc}") from None
                time.sleep(1.5 * (attempt + 1))
                continue
            if resp.status_code < 500 or attempt == 3:
                break
            time.sleep(3 * (attempt + 1))
        try:
            data = resp.json()
        except Exception:
            data = {"raw": resp.text[:500]}
        if resp.status_code >= 400:
            code = str(data.get("code", "")) if isinstance(data, dict) else ""
            message = (
                data.get("message") or data.get("error") or resp.text[:300]
                if isinstance(data, dict)
                else resp.text[:300]
            )
            raise AkashError(resp.status_code, str(message), code=code)
        return data

    # ---- SDL -----------------------------------------------------------

    def sdl(self, spec: BoxSpec, token: str) -> str:
        agent = base64.b64encode(AGENT.read_bytes()).decode()
        setup = f"{spec.setup} ; " if spec.setup else ""
        boot = (
            "mkdir -p /w && cd /w && "
            f"echo {agent} | base64 -d > /w/box_server.py && "
            f"{setup}exec python /w/box_server.py"
        )
        gpu = ""
        if spec.gpus:
            models = ""
            if spec.gpu_models and spec.gpu_models != ["any"]:
                models = "\n".join(f"                - model: {m}" for m in spec.gpu_models)
            gpu = f"""
        gpu:
          units: {spec.gpus}
          attributes:
            vendor:
              nvidia:{chr(10) + models if models else ' []'}"""
        if spec.persist:
            store = f"""
          - size: {spec.disk}
          - name: data
            size: {spec.persist}
            attributes:
              persistent: true
              class: beta3"""
            params = """
    params:
      storage:
        data:
          mount: /w"""
        else:
            store, params = f"\n          size: {spec.disk}", ""
        ceiling = spec.max_uact or uact_for_usd_hr(
            spec.max_usd_hr, self.cfg.block_seconds, self.cfg.usd_per_act
        )
        cpu = int(spec.cpu) if float(spec.cpu).is_integer() else spec.cpu
        return f"""version: "2.0"
services:
  box:
    image: {spec.image}
    command:
      - bash
      - -c
    args:
      - {json.dumps(boot)}
    env:
      - BOX_TOKEN={token}
      - BOX_PORT=8000
    expose:
      - port: 8000
        as: 80
        to:
          - global: true{params}
profiles:
  compute:
    box:
      resources:
        cpu:
          units: {cpu}
        memory:
          size: {spec.mem}
        storage:{store}{gpu}
  placement:
    dcloud:
      pricing:
        box:
          denom: uact
          amount: {ceiling}
deployment:
  box:
    dcloud:
      profile: box
      count: 1
"""

    # ---- bids ----------------------------------------------------------

    def _usd(self, uact: float) -> float:
        return to_usd_hr(uact, self.cfg.block_seconds, self.cfg.usd_per_act)

    def _deny(self, spec: BoxSpec) -> set[str]:
        env = os.environ.get("AKASH_DENY", "")
        return {
            x.strip()
            for x in (
                ",".join(spec.deny_providers)
                + ","
                + ",".join(self.cfg.deny_providers)
                + ","
                + env
            ).split(",")
            if x.strip()
        }

    def bids(self, dseq: str, wait: float | None = None, want: int = 3) -> list[Offer]:
        wait = self.cfg.bid_wait_s if wait is None else wait
        t0 = time.time()
        raw: list = []
        while time.time() - t0 < wait:
            raw = self.api("GET", f"/bids?dseq={dseq}").get("data", [])
            if len(raw) >= want and time.time() - t0 > 20:
                break
            time.sleep(8)
        out = []
        for item in raw:
            bid = item["bid"]
            keys = [
                attr["key"].split("/")[-1]
                for offer in bid.get("resources_offer", [])
                for attr in offer.get("resources", {}).get("gpu", {}).get("attributes", [])
            ]
            price = float(bid["price"]["amount"])
            out.append(
                Offer(
                    provider=bid["id"]["provider"],
                    gpu_model=",".join(sorted(set(keys))) or "cpu",
                    usd_hr=self._usd(price),
                    raw={
                        "dseq": dseq,
                        "gseq": bid["id"]["gseq"],
                        "oseq": bid["id"]["oseq"],
                        "uact": price,
                        "state": bid.get("state"),
                    },
                )
            )
        return sorted(out, key=lambda o: o.usd_hr)

    # ---- lifecycle -----------------------------------------------------

    def quote(self, spec: BoxSpec) -> list[Offer]:
        spec.validate()
        token = secrets.token_hex(16)
        dep = self.api(
            "POST",
            "/deployments",
            json={"data": {"sdl": self.sdl(spec, token), "runtimeLimitHours": 1}},
        )["data"]
        dseq = str(dep["dseq"])
        try:
            return self.bids(dseq, wait=self.cfg.bid_wait_s, want=5)
        finally:
            try:
                self.api("DELETE", f"/deployments/{dseq}")
            except AkashError:
                pass

    def create(self, spec: BoxSpec, offer: Offer | None = None) -> Handle:
        spec.validate()
        deny = self._deny(spec)
        timeout = self.cfg.timeout_min(spec.gpus)
        attempts = max(1, int(spec.retries) + 1)
        last_error = ""

        for _ in range(attempts):
            token = secrets.token_hex(16)
            dep = self.api(
                "POST",
                "/deployments",
                json={
                    "data": {
                        "sdl": self.sdl(spec, token),
                        "runtimeLimitHours": spec.hours,
                    }
                },
            )["data"]
            dseq = str(dep["dseq"])
            created = time.time()
            all_offers = self.bids(dseq)
            usable = [
                o
                for o in all_offers
                if o.usd_hr <= spec.max_usd_hr + 1e-9 and o.provider not in deny
            ]
            if not usable:
                try:
                    self.api("DELETE", f"/deployments/{dseq}")
                except AkashError:
                    pass
                cheapest = min((o.usd_hr for o in all_offers), default=None)
                hint = (
                    f"cheapest bid here ~${cheapest:.2f}/h; raise --max-usd-hr"
                    if cheapest is not None
                    else "no bids arrived; try a smaller --mem/--disk, drop --persist, or retry"
                )
                raise NoBid(f"no acceptable bid at or under ${spec.max_usd_hr:.2f}/h. {hint}")
            if offer:
                preferred = [o for o in usable if o.provider == offer.provider]
                chosen = preferred[0] if preferred else usable[0]
            else:
                chosen = usable[0]

            try:
                self.api(
                    "POST",
                    "/leases",
                    json={
                        "leases": [
                            {
                                "dseq": dseq,
                                "gseq": chosen.raw["gseq"],
                                "oseq": chosen.raw["oseq"],
                                "provider": chosen.provider,
                            }
                        ]
                    },
                )
            except AkashError as exc:
                # the lease may exist even when the provider did not answer
                print(f"lease call said: {exc} (checking whether it exists)", flush=True)

            uri = None
            t0 = time.time()
            while time.time() - t0 < 600:
                dep = self.api("GET", f"/deployments/{dseq}")["data"]
                leases = dep.get("leases") or []
                for lease in leases:
                    for svc in ((lease.get("status") or {}).get("services") or {}).values():
                        if svc.get("uris"):
                            uri = svc["uris"][0]
                if uri or (leases and leases[0].get("state") == "closed"):
                    break
                time.sleep(10)

            if uri:
                url = ("https://" + uri) if not uri.startswith("http") else uri.replace("http://", "https://")
                health = self._wait_health(url, token, timeout * 60)
                if health:
                    return Handle(
                        name=spec.name,
                        backend=self.name,
                        dseq=dseq,
                        provider=chosen.provider,
                        url=url.rstrip("/"),
                        token=token,
                        usd_hr=round(chosen.usd_hr, 4),
                        created=created,
                        hours=spec.hours,
                        gpu=chosen.gpu_model,
                        persist=spec.persist,
                        boot_id=health.get("boot_id"),
                    )

            last_error = f"provider {chosen.provider} did not bring the box up"
            print(f"{last_error}, closing {dseq}", flush=True)
            try:
                self.api("DELETE", f"/deployments/{dseq}")
            except AkashError:
                pass
            deny.add(chosen.provider)

        raise StartFailed(f"gave up after {attempts} attempts: {last_error}")

    def _wait_health(self, url: str, token: str, timeout_s: float) -> dict | None:
        t0 = time.time()
        last = None
        while time.time() - t0 < timeout_s:
            try:
                resp = requests.get(
                    url + "/health",
                    headers={"X-Box-Token": token},
                    timeout=20,
                )
                if resp.status_code == 200:
                    return resp.json()
                seen = resp.status_code
            except requests.RequestException as exc:
                seen = type(exc).__name__
            if seen != last:
                print(f"  {round(time.time() - t0)}s: ingress says {seen}", flush=True)
                last = seen
            time.sleep(10)
        return None

    def status(self, h: Handle) -> BoxStatus:
        dep = self.api("GET", f"/deployments/{h.dseq}")["data"]
        state = str((dep.get("deployment") or {}).get("state", "unknown"))
        escrow = (dep.get("escrow_account") or {}).get("state", {})
        transferred = sum(
            float(x.get("amount", 0)) / 1e6 for x in escrow.get("transferred", [])
        )
        age_h = max(0.0, time.time() - h.created) / 3600
        return BoxStatus(
            state=state,
            url=h.url,
            usd_hr=h.usd_hr,
            spent_usd=round(h.usd_hr * age_h, 4),
            age_h=round(age_h, 3),
            restarts=0,
            boot_id=h.boot_id,
            escrow_transferred_act=round(transferred, 6) if transferred else None,
        )

    def close(self, h: Handle) -> None:
        self.api("DELETE", f"/deployments/{h.dseq}")

    def list_active(self) -> list[Handle]:
        out = []
        skip = 0
        while True:
            data = self.api("GET", f"/deployments?state=active&skip={skip}&limit=100")[
                "data"
            ]
            page = data.get("deployments", [])
            for item in page:
                dep = item.get("deployment", item)
                if dep.get("state") != "active":
                    continue
                ident = dep.get("id", {})
                dseq = str(ident.get("dseq", ""))
                provider = ""
                for lease in item.get("leases", []):
                    provider = str((lease.get("id") or {}).get("provider", ""))
                    break
                out.append(
                    Handle(
                        name="",
                        backend=self.name,
                        dseq=dseq,
                        provider=provider,
                        url="",
                        token="",
                        usd_hr=0.0,
                        created=0.0,
                        hours=0.0,
                        gpu="",
                    )
                )
            pagination = data.get("pagination", {})
            if not pagination.get("hasMore") or not page:
                break
            skip += len(page)
        return out
