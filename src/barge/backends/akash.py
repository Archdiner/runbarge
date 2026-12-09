from __future__ import annotations

import base64
import datetime
import json
import math
import os
import secrets
import sys
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import requests

from ..config import Config
from ..core import images, ledger
from ..core.decisions import choose_offer, provider_history, rank_offers, why_chosen
from ..core.diagnose import Diagnosis, MarketModel, diagnose, market_from_prices
from ..core.pricing import uact_for_usd_hr
from ..core.pricing import usd_hr as to_usd_hr
from ..core.tags import UNKNOWN_TAG, placement_name, tag_from_sdl
from ..errors import (
    AkashError,
    BootFailed,
    BudgetError,
    Cancelled,
    CloseFailed,
    NoBid,
    StartFailed,
)
from .base import (
    DEFAULT_GPU_MODELS,
    RUN_ID_ENV,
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

API = "https://console-api.akash.network/v1"


def runtime_limit_hours(hours: float) -> int:
    return max(1, math.ceil(hours))


UA = {"User-Agent": "barge/0.1"}
AGENT = Path(__file__).resolve().parents[1] / "box" / "agent.py"


VENV_DIRS = ("/opt/venv", "/venv", "/.venv", "/app/.venv", "/opt/conda")


def boot_script(agent_b64: str) -> str:
    dirs = " ".join(VENV_DIRS)
    return (
        "findpy() { command -v python3 || command -v python || "
        f'for d in "${{VIRTUAL_ENV:-/nonexistent}}" {dirs}; do for n in python3 python; do '
        '[ -x "$d/bin/$n" ] && echo "$d/bin/$n" && return; done; done; }; '
        'R=${BOX_ROOT:-/w}; mkdir -p "$R" 2>/dev/null; [ -w "$R" ] || R=/tmp/w; '
        'mkdir -p "$R" && cd "$R" && '
        f"echo {agent_b64} | base64 -d > box_server.py; "
        "PY=`findpy`; "
        'if [ -z "$PY" ] && [ -n "$BOX_SETUP" ]; then sh -c "$BOX_SETUP"; BOX_SETUP_DONE=1; '
        "export BOX_SETUP_DONE; PY=`findpy`; fi; "
        'if [ -z "$PY" ]; then echo "barge: no python3 or python in this image" >&2; '
        "exec sleep 2147483647; fi; "
        'BOX_ROOT="$R" exec "$PY" box_server.py'
    )


def boot_verdict(running_since: float | None, now: float, grace_s: float) -> str:
    if running_since is None or now - running_since < grace_s:
        return ""
    return (
        f"the container has been running for {round(now - running_since)}s with no answer "
        "from the barge agent. That wait covers --setup, so the image is the problem, not "
        "the provider. It needs python3 (or python) and sh. If python is missing, pass "
        '--setup "apt-get update && apt-get install -y python3" (Debian or Ubuntu) or '
        '--setup "apk add --no-cache python3" (Alpine)'
    )


class AkashBackend:
    name = "akash"

    def __init__(self, cfg: Config, api_key: str | None = None):
        self.cfg = cfg
        self.key = api_key or cfg.api_key
        if not self.key:
            raise AkashError(401, "AKASH_API_KEY is not set")

    def api(self, method: str, path: str, **kw: Any) -> dict[str, Any]:
        headers = {"x-api-key": self.key, "Content-Type": "application/json", **UA}
        tries = 4 if method in ("GET", "HEAD", "DELETE") else 1
        for attempt in range(tries):
            try:
                resp = requests.request(method, API + path, headers=headers, timeout=120, **kw)
            except requests.RequestException as exc:
                if attempt == tries - 1:
                    raise AkashError(0, f"network: {exc}") from None
                time.sleep(1.5 * (attempt + 1))
                continue
            if resp.status_code < 500 or attempt == tries - 1:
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
        boot = boot_script(base64.b64encode(AGENT.read_bytes()).decode())
        setup_env = f"\n      - {json.dumps('BOX_SETUP=' + spec.setup)}" if spec.setup else ""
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
        placement = placement_name(spec.run_id or "")
        return f"""version: "2.0"
services:
  box:
    image: {spec.image}
    command:
      - sh
      - -c
    args:
      - {json.dumps(boot)}
    env:
      - BOX_TOKEN={token}
      - BOX_PORT=8000
      - {RUN_ID_ENV}={spec.run_id or "none"}{setup_env}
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
    {placement}:
      pricing:
        box:
          denom: uact
          amount: {ceiling}
deployment:
  box:
    {placement}:
      profile: box
      count: 1
"""

    def block_seconds(self) -> float:
        if not os.environ.get("AKASH_BLOCK_SECONDS"):
            cached = getattr(self, "_block_s", None)
            if cached:
                return float(cached)
            try:
                payload: Any = self.api("GET", "/blocks?limit=2")
                rows: list[Any] = (
                    payload if isinstance(payload, list) else list(payload.get("data") or [])
                )
                times = [
                    datetime.datetime.fromisoformat(str(row["datetime"]).replace("Z", "+00:00"))
                    for row in rows
                    if isinstance(row, dict) and row.get("datetime")
                ]
                if len(times) >= 2:
                    gap = float(abs((times[1] - times[0]).total_seconds()))
                    if 3 <= gap <= 15:
                        self._block_s: float = gap
                        self.cfg.block_seconds = gap
                        return gap
            except Exception:
                pass
        return self.cfg.block_seconds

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

    def bids(
        self,
        dseq: str,
        wait: float | None = None,
        want: int = 3,
        tick: Callable[[], None] | None = None,
    ) -> list[Offer]:
        wait = self.cfg.bid_wait_s if wait is None else wait
        t0 = time.time()
        raw: list[Any] = []
        while time.time() - t0 < wait:
            if tick is not None:
                tick()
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

    def market(self) -> dict[str, MarketModel] | None:
        try:
            return market_from_prices(self.api("GET", "/gpu-prices"))
        except AkashError:
            return None

    def explain(self, spec: BoxSpec, offers: list[Offer], deny: set[str]) -> Diagnosis:
        return diagnose(spec, offers, deny, self.market() if spec.gpus else None)

    def quote(self, spec: BoxSpec) -> list[Offer]:
        from ..core.state import State

        spec = self._with_models(spec)
        spec.validate()
        self.block_seconds()
        token = secrets.token_hex(16)
        run_id = spec.run_id or f"{self.cfg.installation_id}:{secrets.token_hex(8)}"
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
        on_event: OnEvent | None = None,
        should_stop: ShouldStop | None = None,
    ) -> Handle:
        spec = self._with_models(spec)
        spec.validate()
        emit = on_event or (lambda _event: None)
        deny = self._deny(spec)
        timeout = self.cfg.timeout_min(spec.gpus)
        info = images.inspect(spec.image)
        if info is not None:
            if not self.cfg.start_timeout_set:
                timeout = images.start_timeout_min(timeout, info.size_bytes)
            emit(
                Progress(Phase.CREATING, note=images.preflight_note(info, spec.max_usd_hr, timeout))
            )
        attempts = max(1, int(spec.retries) + 1)
        last_error = ""
        history = provider_history(ledger.read(self.cfg.ledger_path), spec.image, time.time())
        deadline = time.time() + spec.hours * 3600
        spent_attempts = 0.0

        for _ in range(attempts):
            if should_stop is not None and should_stop():
                raise Cancelled("stopped by `barge down`")
            remaining_s = deadline - time.time()
            if remaining_s < 5:
                raise StartFailed(f"the {spec.hours:g}h runtime limit is used up")
            attempt_hours = min(spec.hours, remaining_s / 3600)
            if spec.budget_usd is not None:
                worst_remaining = spec.max_usd_hr * remaining_s / 3600
                if spent_attempts + worst_remaining > spec.budget_usd + 1e-9:
                    raise BudgetError(
                        f"--budget ${spec.budget_usd:.2f} would be exceeded: "
                        f"${spent_attempts:.4f} spent, "
                        f"${worst_remaining:.2f} worst case left"
                    )
            attempt_spec = replace(spec, hours=attempt_hours)
            token = secrets.token_hex(16)
            dep = self.api(
                "POST",
                "/deployments",
                json={
                    "data": {
                        "sdl": self.sdl(attempt_spec, token),
                        "runtimeLimitHours": max(1, math.ceil(attempt_hours)),
                    }
                },
            )["data"]
            dseq = str(dep["dseq"])
            created = time.time()

            def tick(dseq: str = dseq) -> None:
                if should_stop is not None and should_stop():
                    raise Cancelled("stopped by `barge down`")

            emit(Progress(Phase.BIDDING, dseq=dseq))
            chosen = None
            leased_at = 0.0
            try:
                all_offers = self.bids(dseq, tick=tick)
                chosen = choose_offer(
                    all_offers,
                    spec.max_usd_hr,
                    deny,
                    offer.provider if offer else None,
                    history,
                )
                if chosen is None:
                    found = self.explain(spec, all_offers, deny)
                    raise NoBid(found.message(), found.next_steps)

                tick()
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
                tick()
                leased_at = time.time()
                emit(
                    Progress(
                        Phase.LEASED,
                        dseq=dseq,
                        provider=chosen.provider,
                        gpu=chosen.gpu_model,
                        usd_hr=chosen.usd_hr,
                        uact=float(chosen.raw.get("uact") or 0),
                        note=why_chosen(
                            chosen, rank_offers(all_offers, spec.max_usd_hr, deny), history
                        ),
                    )
                )
                uri = None
                lease_deadline = leased_at + timeout * 60
                while time.time() < lease_deadline:
                    tick()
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
                    emit(Progress(Phase.BOOTING, dseq=dseq, note="waiting for the container"))
                    remaining_s = max(1.0, lease_deadline - time.time())
                    health = self._wait_health(url, token, remaining_s, dseq, emit, tick)
                    if health:
                        tick()
                        return Handle(
                            name=spec.name,
                            backend=self.name,
                            dseq=dseq,
                            provider=chosen.provider,
                            url=url.rstrip("/"),
                            token=token,
                            usd_hr=round(chosen.usd_hr, 4),
                            created=created,
                            hours=attempt_hours,
                            gpu=chosen.gpu_model,
                            persist=spec.persist,
                            boot_id=health.get("boot_id"),
                            run_id=spec.run_id,
                        )

                elapsed = max(0.0, time.time() - leased_at)
                last_error = (
                    f"provider {chosen.provider} did not bring the box up within "
                    f"{round(elapsed)}s (limit {timeout:g} min)"
                )
            except Cancelled:
                if chosen is not None and leased_at:
                    emit(self._failed(dseq, chosen, leased_at, "cancelled", cause="cancelled"))
                    spent_attempts += chosen.usd_hr * max(0.0, time.time() - leased_at) / 3600
                self._close_verified(dseq)
                raise
            except BootFailed as exc:
                if chosen is not None:
                    emit(self._failed(dseq, chosen, leased_at, str(exc), cause="image"))
                    spent_attempts += chosen.usd_hr * max(0.0, time.time() - leased_at) / 3600
                self._close_verified(dseq)
                raise
            except NoBid:
                self._close_verified(dseq)
                raise
            except BaseException as exc:
                if chosen is not None and leased_at:
                    emit(self._failed(dseq, chosen, leased_at, type(exc).__name__))
                    spent_attempts += chosen.usd_hr * max(0.0, time.time() - leased_at) / 3600
                self._close_verified(dseq)
                raise

            emit(self._failed(dseq, chosen, leased_at, last_error))
            spent_attempts += chosen.usd_hr * max(0.0, time.time() - leased_at) / 3600
            self._close_verified(dseq)
            deny.add(chosen.provider)

        raise StartFailed(f"gave up after {attempts} attempts: {last_error}")

    @staticmethod
    def _failed(
        dseq: str, chosen: Offer, leased_at: float, reason: str, cause: str = "provider"
    ) -> AttemptFailed:
        return AttemptFailed(
            dseq=dseq,
            provider=chosen.provider,
            gpu=chosen.gpu_model,
            usd_hr=round(chosen.usd_hr, 4),
            uact=float(chosen.raw.get("uact") or 0),
            leased_at=leased_at,
            closed_at=time.time(),
            reason=reason,
            cause=cause,
        )

    def _wait_health(
        self,
        url: str,
        token: str,
        timeout_s: float,
        dseq: str,
        emit: OnEvent,
        tick: Callable[[], None],
    ) -> dict[str, Any] | None:
        t0 = time.time()
        seen: str | int = 0
        next_check = 0.0
        running_since: float | None = None
        ever_running = False
        while time.time() - t0 < timeout_s:
            tick()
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
            if elapsed >= next_check:
                next_check = elapsed + 30
                running = self._running_replicas(dseq) > 0
                if running:
                    ever_running = True
                if running and running_since is None:
                    running_since = time.time()
                verdict = boot_verdict(running_since, time.time(), self.cfg.agent_grace_s)
                if verdict:
                    raise BootFailed(verdict)
                note = (
                    "container is running, waiting for the barge agent"
                    if running_since
                    else f"downloading the image or starting the container ({seen})"
                )
                emit(Progress(Phase.BOOTING, dseq=dseq, note=note))
            time.sleep(10)
        if not ever_running:
            raise BootFailed(
                "the container never started on this provider, so barge does not retry "
                "the same image elsewhere. Check that the image has sh and python3 or "
                "python, or pass --setup"
            )
        return None

    def _running_replicas(self, dseq: str) -> int:
        try:
            dep = self.api("GET", f"/deployments/{dseq}")["data"]
        except AkashError:
            return 0
        total = 0
        for lease in dep.get("leases") or []:
            for svc in ((lease.get("status") or {}).get("services") or {}).values():
                total += int(svc.get("available_replicas") or 0)
        return total

    def spend(self, days: int = 7) -> tuple[dict[str, float], dict[str, float]]:
        end = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 86400))
        start = time.strftime("%Y-%m-%d", time.gmtime(time.time() - days * 86400))
        data = self.api("GET", f"/deployment-spend?startDate={start}&endDate={end}")["data"]
        by_dseq = {
            str(d.get("dseq")): round(float(d.get("consumedUsd") or 0), 4)
            for d in data.get("deployments") or []
        }
        by_day: dict[str, float] = {}
        for day in data.get("days") or []:
            key = str(day.get("date"))
            by_day[key] = round(by_day.get(key, 0.0) + float(day.get("consumedUsd") or 0), 4)
        return by_dseq, by_day

    def deployment_state(self, dseq: str) -> str:
        try:
            dep = self.api("GET", f"/deployments/{dseq}")["data"]
        except AkashError as exc:
            if exc.status == 404:
                return "missing"
            raise
        return str((dep.get("deployment") or {}).get("state") or "unknown")

    def funding(self) -> str | None:
        try:
            me = self.api("GET", "/user/me")
            user = (me.get("data") or me).get("id")
            wallets = self.api("GET", f"/wallets?userId={user}").get("data") or []
        except (AkashError, AttributeError):
            return None
        if not wallets:
            return None
        return "trial" if wallets[0].get("isTrialing") else "balance"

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
        last = "no reply"
        missing = 0
        while time.time() < deadline:
            try:
                dep = self.api("GET", f"/deployments/{dseq}")["data"]
                if (dep.get("deployment") or {}).get("state") == "closed":
                    return
                last = str((dep.get("deployment") or {}).get("state") or "unknown")
                missing = 0
            except AkashError as exc:
                last = f"HTTP {exc.status}"
                missing = missing + 1 if exc.status == 404 else 0
                if missing >= 3:
                    print(
                        f"deployment {dseq} vanished (three 404s); treating it as gone",
                        file=sys.stderr,
                        flush=True,
                    )
                    return
            time.sleep(2)
        raise CloseFailed(
            f"deployment {dseq} did not confirm closed (last {last}); it may still bill"
        )

    def reconcile(
        self,
        installation_id: str,
        owned_run_ids: set[str],
        orphans: set[str],
        apply: bool = True,
    ) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {
            "closed": [],
            "orphans": [],
            "unknown": [],
            "foreign": [],
        }
        for handle in self.list_active():
            try:
                tag = self.tag(handle.dseq)
            except AkashError:
                continue
            if not tag:
                continue
            if tag == UNKNOWN_TAG:
                out["unknown"].append(handle.dseq)
                continue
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

    def tag(self, dseq: str) -> str:
        dep = self.api("GET", f"/deployments/{dseq}")["data"]
        sdl = (dep.get("consoleSettings") or {}).get("sdl") or ""
        return tag_from_sdl(sdl, RUN_ID_ENV)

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
