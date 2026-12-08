from __future__ import annotations

import base64
import json
import os
import re
import secrets
import sys
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import requests

from ..config import Config
from ..core.decisions import choose_offer
from ..core.pricing import uact_for_usd_hr
from ..core.pricing import usd_hr as to_usd_hr
from ..errors import AkashError, CloseFailed, NoBid, StartFailed
from .base import (
    DEFAULT_GPU_MODELS,
    RUN_ID_ENV,
    BoxSpec,
    BoxStatus,
    Handle,
    Offer,
    OwnedDeployment,
)

API = "https://console-api.akash.network/v1"
UA = {"User-Agent": "barge/0.1"}
AGENT = Path(__file__).resolve().parents[1] / "box" / "agent.py"


class AkashBackend:
    name = "akash"

    def __init__(self, cfg: Config, api_key: str | None = None):
        self.cfg = cfg
        self.key = api_key or cfg.api_key
        if not self.key:
            raise AkashError(401, "AKASH_API_KEY is not set")

    def api(self, method: str, path: str, **kw: Any) -> dict[str, Any]:
        headers = {"x-api-key": self.key, "Content-Type": "application/json", **UA}
        for attempt in range(4):
            try:
                resp = requests.request(method, API + path, headers=headers, timeout=120, **kw)
            except requests.RequestException as exc:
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
        return cast(dict[str, Any], data)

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
            models_list = spec.gpu_models
            if not models_list or models_list == ["any"]:
                models_list = list(DEFAULT_GPU_MODELS)
            models = "\n".join(f"                - model: {m}" for m in models_list)
            gpu = f"""
        gpu:
          units: {spec.gpus}
          attributes:
            vendor:
              nvidia:
{models}"""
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
      - {RUN_ID_ENV}={spec.run_id or "none"}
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

    def _usd(self, uact: float) -> float:
        return to_usd_hr(uact, self.cfg.block_seconds, self.cfg.usd_per_act)

    def _deny(self, spec: BoxSpec) -> set[str]:
        env = os.environ.get("AKASH_DENY", "")
        return {
            x.strip()
            for x in (
                ",".join(spec.deny_providers) + "," + ",".join(self.cfg.deny_providers) + "," + env
            ).split(",")
            if x.strip()
        }

    def bids(self, dseq: str, wait: float | None = None, want: int = 3) -> list[Offer]:
        wait = self.cfg.bid_wait_s if wait is None else wait
        t0 = time.time()
        raw: list[Any] = []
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

    def live_models(self) -> list[str]:
        try:
            details = (self.api("GET", "/gpu").get("gpus") or {}).get("details") or {}
        except AkashError:
            return []
        out: list[str] = []
        for entry in details.get("nvidia", []):
            model = str(entry.get("model") or "").strip()
            if model and model not in out:
                out.append(model)
        return out

    def _with_models(self, spec: BoxSpec) -> BoxSpec:
        if not spec.gpus or spec.gpu_models not in (["any"], []):
            return spec
        models = self.live_models()
        if not models:
            raise NoBid("no nvidia models are listed right now; pin one with --gpu")
        return replace(spec, gpu_models=models)

    def quote(self, spec: BoxSpec) -> list[Offer]:
        from ..core.state import State

        spec = self._with_models(spec)
        spec.validate()
        token = secrets.token_hex(16)
        run_id = spec.run_id or ("quote-" + secrets.token_hex(4))
        tagged = replace(spec, run_id=run_id)
        state = State(self.cfg)
        created = time.time()
        state.write_intent(
            run_id,
            {
                "run_id": run_id,
                "name": "quote",
                "created": created,
                "deadline": created + 3600,
                "phase": "creating",
                "pid": os.getpid(),
                "proc_start": state.proc_start(os.getpid()),
                "spec": spec.to_dict(),
            },
        )
        lock = state.acquire_lock(run_id)
        dseq = ""
        try:
            dep = self.api(
                "POST",
                "/deployments",
                json={"data": {"sdl": self.sdl(tagged, token), "runtimeLimitHours": 1}},
            )["data"]
            dseq = str(dep["dseq"])
            state.update_intent(run_id, dseq=dseq, phase="open")
            return self.bids(dseq, wait=self.cfg.bid_wait_s, want=5)
        finally:
            try:
                if dseq:
                    self._close_verified(dseq)
                    state.close_intent(run_id, "quote")
                else:
                    state.close_intent(run_id, "no deployment")
            finally:
                if lock is not None:
                    state.release_lock(lock)

    def create(
        self,
        spec: BoxSpec,
        offer: Offer | None = None,
        on_deploy: Callable[[str], None] | None = None,
    ) -> Handle:
        spec = self._with_models(spec)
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
            print(f"deployment {dseq} created", file=sys.stderr, flush=True)
            if on_deploy is not None:
                on_deploy(dseq)
            chosen = None
            try:
                all_offers = self.bids(dseq)
                chosen = choose_offer(
                    all_offers,
                    spec.max_usd_hr,
                    deny,
                    offer.provider if offer else None,
                )
                if chosen is None:
                    cheapest = min((o.usd_hr for o in all_offers), default=None)
                    hint = (
                        f"cheapest bid here ~${cheapest:.2f}/h; raise --max-usd-hr"
                        if cheapest is not None
                        else "no bids arrived; try a smaller --mem/--disk, drop --persist, or retry"
                    )
                    raise NoBid(f"no acceptable bid at or under ${spec.max_usd_hr:.2f}/h. {hint}")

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
                    print(
                        f"lease call said: {exc} (checking whether it exists)",
                        file=sys.stderr,
                        flush=True,
                    )

                print(
                    f"leased {chosen.provider} {chosen.gpu_model} at ${chosen.usd_hr:.2f}/h",
                    file=sys.stderr,
                    flush=True,
                )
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
                    url = (
                        "https://" + uri
                        if not uri.startswith("http")
                        else uri.replace("http://", "https://")
                    )
                    print(f"ingress {url}", file=sys.stderr, flush=True)
                    health = self._wait_health(url, token, timeout * 60, chosen.usd_hr)
                    if health:
                        print("container ready", file=sys.stderr, flush=True)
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
                            run_id=spec.run_id,
                        )

                last_error = f"provider {chosen.provider} did not bring the box up"
                print(f"{last_error}, closing {dseq}", file=sys.stderr, flush=True)
            except NoBid:
                self._close_verified(dseq)
                raise
            except BaseException:
                self._close_verified(dseq)
                raise

            self._close_verified(dseq)
            deny.add(chosen.provider)

        raise StartFailed(f"gave up after {attempts} attempts: {last_error}")

    def _wait_health(
        self, url: str, token: str, timeout_s: float, usd_hr: float
    ) -> dict[str, Any] | None:
        t0 = time.time()
        seen: str | int = 0
        next_report = 0.0
        while time.time() - t0 < timeout_s:
            try:
                resp = requests.get(
                    url + "/health",
                    headers={"X-Box-Token": token},
                    timeout=20,
                )
                if resp.status_code == 200:
                    return cast(dict[str, Any], resp.json())
                seen = resp.status_code
            except requests.RequestException as exc:
                seen = type(exc).__name__
            elapsed = time.time() - t0
            if elapsed >= next_report:
                spent = usd_hr * elapsed / 3600
                print(
                    f"  {round(elapsed)}s: ingress says {seen}, ~${spent:.4f} spent",
                    file=sys.stderr,
                    flush=True,
                )
                next_report = elapsed + 15
            time.sleep(10)
        return None

    def balance(self) -> float | None:
        try:
            data = self.api("GET", "/balances")["data"]
            return float(data["total"]) / 1e6
        except Exception:
            return None

    def status(self, h: Handle) -> BoxStatus:
        dep = self.api("GET", f"/deployments/{h.dseq}")["data"]
        state = str((dep.get("deployment") or {}).get("state", "unknown"))
        escrow = (dep.get("escrow_account") or {}).get("state", {})
        transferred = sum(float(x.get("amount", 0)) / 1e6 for x in escrow.get("transferred", []))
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

    def close(self, owned: OwnedDeployment) -> None:
        if owned.backend != self.name:
            raise CloseFailed(f"not a {self.name} deployment")
        self._close_verified(owned.dseq)

    def _close_verified(self, dseq: str, timeout_s: float = 60.0) -> None:
        try:
            self.api("DELETE", f"/deployments/{dseq}")
        except AkashError as exc:
            if exc.status != 404:
                raise CloseFailed(f"delete {dseq} failed: {exc}") from None
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            try:
                dep = self.api("GET", f"/deployments/{dseq}")["data"]
                if (dep.get("deployment") or {}).get("state") == "closed":
                    return
            except AkashError as exc:
                if exc.status == 404:
                    return
            time.sleep(2)
        raise CloseFailed(f"deployment {dseq} did not confirm closed")

    def reconcile(
        self,
        installation_id: str,
        owned_run_ids: set[str],
        orphans: set[str],
        apply: bool = True,
    ) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {"closed": [], "orphans": [], "foreign": []}
        for handle in self.list_active():
            try:
                dep = self.api("GET", f"/deployments/{handle.dseq}")["data"]
            except AkashError:
                continue
            sdl = (dep.get("consoleSettings") or {}).get("sdl") or ""
            match = re.search(rf"{re.escape(RUN_ID_ENV)}=([^\s\"']+)", sdl)
            if not match:
                continue
            tag = match.group(1)
            if not tag.startswith(f"{installation_id}:"):
                out["foreign"].append(f"{handle.dseq}:{tag}")
                continue
            if tag in owned_run_ids:
                continue
            if tag not in orphans:
                out["foreign"].append(f"{handle.dseq}:{tag} (own install, not orphan)")
                continue
            if not apply:
                out["orphans"].append(handle.dseq)
                continue
            self._close_verified(handle.dseq)
            out["closed"].append(handle.dseq)
        return out

    def list_active(self) -> list[Handle]:
        out = []
        skip = 0
        while True:
            data = self.api("GET", f"/deployments?state=active&skip={skip}&limit=100")["data"]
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
