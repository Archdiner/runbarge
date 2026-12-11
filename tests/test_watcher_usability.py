from __future__ import annotations

import hashlib
import hmac
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fakes import world

from barge.akash.ops import TransientError
from barge.akash.transport import RequestsTransport, Response
from barge.kernel.ids import box_name, job_name
from barge.kernel.outcome import InvalidInput, Kind
from barge.kernel.presets import (
    IMAGE_PRESETS,
    apply_preset,
    resolve_preset,
    status_risk_metrics,
)
from barge.kernel.spec import BoxSpec
from barge.store.config import load_settings
from barge.workflows.write import init_cmd, jobs, up
from barge.workflows.write.watcher import (
    WebhookNotifier,
    watch_detached,
    watcher_sdl,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
RECIPES_DIR = REPO_ROOT / "recipes"
GPU = BoxSpec(
    gpu_models=("rtx4090",),
    gpus=1,
    cpu=4,
    mem="16Gi",
    disk="20Gi",
    hours=1.0,
    max_usd_hr=1.0,
)


@dataclass
class ReceivedHook:
    body: bytes
    json_data: dict[str, Any]
    headers: dict[str, str]


@dataclass
class HookServer:
    url: str
    received: list[ReceivedHook] = field(default_factory=list)
    status_code: int = 200
    lock: threading.Lock = field(default_factory=threading.Lock)


@contextmanager
def webhook_receiver(status_code: int = 200) -> Iterator[HookServer]:
    state = HookServer(url="", status_code=status_code)

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            parsed = json.loads(raw.decode("utf-8"))
            hdrs = {k.lower(): v for k, v in self.headers.items()}
            with state.lock:
                state.received.append(ReceivedHook(body=raw, json_data=parsed, headers=hdrs))
            self.send_response(state.status_code)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, format: str, *args: object) -> None:
            return None

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    state.url = f"http://127.0.0.1:{port}/hook"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()


def verify_signature(body: bytes, header: str, secret: str) -> bool:
    expected = "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header)


class TestPresetsAndRiskMetrics:
    def test_image_presets_catalog(self) -> None:
        assert set(IMAGE_PRESETS) == {"vllm", "pytorch", "pytorch-devel", "whisper"}
        assert IMAGE_PRESETS["vllm"].image == "vllm/vllm-openai:v0.6.4.post1"
        assert IMAGE_PRESETS["vllm"].default_mem == "48Gi"
        assert IMAGE_PRESETS["pytorch"].image == "pytorch/pytorch:2.5.1-cuda12.4-cudnn9-runtime"
        assert IMAGE_PRESETS["pytorch-devel"].image == "pytorch/pytorch:2.5.1-cuda12.4-cudnn9-devel"
        assert IMAGE_PRESETS["whisper"].image == "python:3.12-slim"
        assert IMAGE_PRESETS["whisper"].setup == "pip install -q faster-whisper"

    def test_resolve_preset_case_insensitive_and_unknown(self) -> None:
        assert resolve_preset("VLLM") == IMAGE_PRESETS["vllm"]
        assert resolve_preset("  PyTorch ") == IMAGE_PRESETS["pytorch"]
        assert resolve_preset("PyTorch-Devel") == IMAGE_PRESETS["pytorch-devel"]
        assert resolve_preset("Whisper") == IMAGE_PRESETS["whisper"]

        with pytest.raises(InvalidInput) as exc_info:
            resolve_preset("unknown-img")
        msg = str(exc_info.value)
        assert "pytorch" in msg
        assert "vllm" in msg
        assert "whisper" in msg

    def test_apply_preset_respects_overrides(self) -> None:
        default_spec = BoxSpec()
        whisper_spec = apply_preset(default_spec, "whisper")
        assert whisper_spec.image == "python:3.12-slim"
        assert whisper_spec.setup == "pip install -q faster-whisper"

        custom_img = BoxSpec(image="myorg/custom:v2")
        applied_custom_img = apply_preset(custom_img, "whisper")
        assert applied_custom_img.image == "myorg/custom:v2"
        assert applied_custom_img.setup == "pip install -q faster-whisper"

        custom_setup = BoxSpec(setup="pip install my-fork")
        applied_custom_setup = apply_preset(custom_setup, "whisper")
        assert applied_custom_setup.image == "python:3.12-slim"
        assert applied_custom_setup.setup == "pip install my-fork"

    def test_status_risk_metrics(self) -> None:
        no_ckpt = status_risk_metrics(
            active_epoch=2,
            spent_usd=1.2345678,
            now=500.0,
            last_checkpoint_at=None,
            sync_interval_s=60.0,
        )
        assert no_ckpt == {
            "active_epoch": 2,
            "live_spend_usd": 1.234568,
            "last_checkpoint_age_s": None,
            "max_work_at_risk_s": 60.0,
        }

        recent = status_risk_metrics(
            active_epoch=1,
            spent_usd=0.5,
            now=125.0,
            last_checkpoint_at=100.0,
            sync_interval_s=60.0,
        )
        assert recent["last_checkpoint_age_s"] == 25.0
        assert recent["max_work_at_risk_s"] == 25.0

        overdue = status_risk_metrics(
            active_epoch=1,
            spent_usd=0.5,
            now=300.0,
            last_checkpoint_at=100.0,
            sync_interval_s=60.0,
        )
        assert overdue["last_checkpoint_age_s"] == 200.0
        assert overdue["max_work_at_risk_s"] == 60.0


class TestWebhookAndWatcher:
    @pytest.fixture(autouse=True)
    def _enable_experimental(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("BARGE_EXPERIMENTAL", "1")

    def test_webhook_notifier_hmac_and_error_handling(self) -> None:
        secret = "top-secret-key"
        transport = RequestsTransport()
        with webhook_receiver() as srv:
            notifier = WebhookNotifier(transport, srv.url, secret)
            ok_sent = notifier.notify("started", {"box": "exp1", "job": "train"})
            assert ok_sent is True
            assert len(srv.received) == 1
            hook = srv.received[0]
            assert hook.json_data == {
                "event": "started",
                "payload": {"box": "exp1", "job": "train"},
            }
            sig = hook.headers.get("x-barge-signature", "")
            assert verify_signature(hook.body, sig, secret)
            assert not verify_signature(hook.body, sig, "wrong-secret")

        with webhook_receiver(status_code=500) as err_srv:
            notifier_500 = WebhookNotifier(transport, err_srv.url, secret)
            assert notifier_500.notify("failed", {"box": "exp1"}) is False

        class BrokenTransport:
            def send(
                self,
                method: str,
                url: str,
                *,
                timeout: float,
                headers: Any = None,
                json_body: Any = None,
                data: bytes | None = None,
            ) -> Response:
                raise TransientError(0, "network down")

        assert (
            WebhookNotifier(BrokenTransport(), "http://127.0.0.1:9/hook").notify("started", {})
            is False
        )
        assert WebhookNotifier(transport, "").notify("started", {}) is False

    def test_watcher_sdl_is_tiny_cpu_and_safe(self) -> None:
        sdl = watcher_sdl(
            "train-1", "job-1", "https://hooks.example.com/barge?token=abc", poll_s=15.0
        )
        assert 'version: "2.0"' in sdl
        assert "image: python:3.12-slim" in sdl
        assert "units: 0.5" in sdl
        assert "size: 512Mi" in sdl
        assert "size: 1Gi" in sdl
        assert "gpu:" not in sdl
        assert "$(" not in sdl
        assert "AKASH_API_KEY" not in sdl

        with pytest.raises(InvalidInput):
            watcher_sdl("train-1", "job-1", "ftp://invalid", poll_s=15.0)
        with pytest.raises(InvalidInput):
            watcher_sdl("train-1", "job-1", "https://hooks.example.com", poll_s=0.0)
        with pytest.raises(InvalidInput):
            watcher_sdl("train-1", "job-1", "https://hooks.example.com/$(SECRET)", poll_s=10.0)

    def test_watch_detached_completed_and_failed_deliver_signed_webhooks(self) -> None:
        secret = "hook-secret-123"
        with webhook_receiver() as srv, world() as w:
            bname = box_name("watch-ok")
            jname = job_name("run1")
            up.start_box(w.env, bname, GPU, w.env.budget(600))
            jobs.exec_job(w.env, bname, jname, "echo hello-watch", False, w.env.budget(60))

            outcome = watch_detached(
                w.env,
                bname,
                jname,
                w.env.budget(600),
                every=0.2,
                unreachable_min=5.0,
                webhook_url=srv.url,
                webhook_secret=secret,
                close_on_done=True,
            )
            assert outcome.kind is Kind.OK
            assert w.akash.active() == []

            events = [h.json_data["event"] for h in srv.received]
            assert events == ["started", "completed"]
            for hook in srv.received:
                assert verify_signature(hook.body, hook.headers["x-barge-signature"], secret)
            assert srv.received[1].json_data["payload"]["job_exit"] == 0

            status_file = w.env.root / f"watcher-{bname}.json"
            assert status_file.exists()
            status = json.loads(status_file.read_text())
            assert status["status"] == "completed"
            assert status["outcome"] == "ok"
            assert status["exit_code"] == 0
            assert status["closed"] is True

        with webhook_receiver() as srv, world() as w:
            bname = box_name("watch-fail")
            jname = job_name("runfail")
            up.start_box(w.env, bname, GPU, w.env.budget(600))
            jobs.exec_job(w.env, bname, jname, "exit 9", False, w.env.budget(60))

            outcome = watch_detached(
                w.env,
                bname,
                jname,
                w.env.budget(600),
                every=0.2,
                unreachable_min=5.0,
                webhook_url=srv.url,
                webhook_secret=secret,
                close_on_done=True,
            )
            assert outcome.kind is Kind.JOB_FAILED
            assert w.akash.active() == []

            events = [h.json_data["event"] for h in srv.received]
            assert events == ["started", "failed"]
            for hook in srv.received:
                assert verify_signature(hook.body, hook.headers["x-barge-signature"], secret)
            assert srv.received[1].json_data["payload"]["job_exit"] == 9

            status = json.loads((w.env.root / f"watcher-{bname}.json").read_text())
            assert status["status"] == "failed"
            assert status["outcome"] == "job_failed"
            assert status["exit_code"] == 9

    def test_watch_detached_budget_halted_delivers_signed_webhook(self) -> None:
        secret = "budget-secret"
        capped_gpu = BoxSpec(
            gpu_models=("rtx4090",),
            gpus=1,
            cpu=4,
            mem="16Gi",
            disk="20Gi",
            hours=1.0,
            max_usd_hr=0.1,
            budget_usd=0.005,
        )
        with webhook_receiver() as srv, world() as w:
            bname = box_name("watch-budget")
            jname = job_name("longjob")
            up.start_box(w.env, bname, capped_gpu, w.env.budget(3600))
            jobs.exec_job(w.env, bname, jname, "sleep 5", False, w.env.budget(60))
            w.env.settings = replace(w.env.settings, usd_per_act=5.0)

            outcome = watch_detached(
                w.env,
                bname,
                jname,
                w.env.budget(3600),
                every=120.0,
                unreachable_min=5.0,
                webhook_url=srv.url,
                webhook_secret=secret,
                close_on_done=True,
            )
            assert outcome.kind is Kind.BUDGET_EXCEEDED
            assert w.akash.active() == []

            events = [h.json_data["event"] for h in srv.received]
            assert events == ["started", "budget_halted"]
            for hook in srv.received:
                assert verify_signature(hook.body, hook.headers["x-barge-signature"], secret)

            status = json.loads((w.env.root / f"watcher-{bname}.json").read_text())
            assert status["status"] == "budget_halted"
            assert status["outcome"] == "budget_exceeded"
            assert status["closed"] is True

    def test_watch_detached_unreachable_and_dead_webhook(self) -> None:
        secret = "unreach-secret"
        with webhook_receiver() as srv, world() as w:
            bname = box_name("watch-unreach")
            jname = job_name("unreachjob")
            rec = up.start_box(w.env, bname, GPU, w.env.budget(600))
            assert rec.ready is not None
            box_url = rec.ready.url
            jobs.exec_job(w.env, bname, jname, "sleep 5", False, w.env.budget(60))

            orig_send = w.akash.send

            def send_with_box_404(
                method: str,
                url: str,
                *,
                timeout: float,
                headers: Any = None,
                json_body: Any = None,
                data: bytes | None = None,
            ) -> Response:
                if url.startswith(box_url):
                    return Response(404, b"<html><body>404 page not found</body></html>")
                return orig_send(
                    method, url, timeout=timeout, headers=headers, json_body=json_body, data=data
                )

            with patch.object(w.akash, "send", side_effect=send_with_box_404):
                outcome = watch_detached(
                    w.env,
                    bname,
                    jname,
                    w.env.budget(600),
                    every=5.0,
                    unreachable_min=0.1,
                    webhook_url=srv.url,
                    webhook_secret=secret,
                    close_on_done=True,
                )
            assert outcome.kind is Kind.BOX_UNREACHABLE
            assert [h.json_data["event"] for h in srv.received] == ["started", "unreachable"]
            for hook in srv.received:
                assert verify_signature(hook.body, hook.headers["x-barge-signature"], secret)
            status = json.loads((w.env.root / f"watcher-{bname}.json").read_text())
            assert status["status"] == "unreachable"
            assert all(ev["delivered"] is True for ev in status["events"])

        with webhook_receiver(status_code=503) as err_srv, world() as w:
            bname = box_name("watch-deadhook")
            jname = job_name("quickjob")
            up.start_box(w.env, bname, GPU, w.env.budget(600))
            jobs.exec_job(w.env, bname, jname, "echo ok", False, w.env.budget(60))

            outcome = watch_detached(
                w.env,
                bname,
                jname,
                w.env.budget(600),
                every=0.2,
                unreachable_min=5.0,
                webhook_url=err_srv.url,
                webhook_secret="abc",
                close_on_done=True,
            )
            assert outcome.kind is Kind.OK
            assert [h.json_data["event"] for h in err_srv.received] == ["started", "completed"]
            status = json.loads((w.env.root / f"watcher-{bname}.json").read_text())
            assert status["status"] == "completed"
            assert all(ev["delivered"] is False for ev in status["events"])


class TestInitConfig:
    def test_init_config_creates_refuses_overwrite_and_roundtrips(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "barge" / "config.toml"
            res = init_cmd.init_config(
                cfg,
                budget_usd_per_day=25.5,
                require_pilot=True,
                deny=("akash1providerbad0000000000000000000000000000", "provider-b"),
            )
            assert res.kind is Kind.OK
            assert cfg.exists()
            mode = stat.S_IMODE(cfg.stat().st_mode)
            assert mode == 0o600

            parsed = tomllib.loads(cfg.read_text())
            assert parsed["budget_usd_per_day"] == 25.5
            loaded = load_settings(cfg, env={})
            assert loaded.budget_usd_per_day == 25.5
            assert loaded.require_pilot is True
            assert loaded.deny_providers == (
                "akash1providerbad0000000000000000000000000000",
                "provider-b",
            )

            with pytest.raises(InvalidInput):
                init_cmd.init_config(cfg, budget_usd_per_day=12.0, force=False)

            res2 = init_cmd.init_config(
                cfg, budget_usd_per_day=12.0, require_pilot=False, force=True
            )
            assert res2.kind is Kind.OK
            loaded2 = load_settings(cfg, env={})
            assert loaded2.budget_usd_per_day == 12.0
            assert loaded2.require_pilot is False
            assert loaded2.deny_providers == ()

            with pytest.raises(InvalidInput):
                init_cmd.render_config_toml(budget_usd_per_day=0.0)


class TestRecipesDryRun:
    @pytest.mark.parametrize(
        "recipe_name",
        ["lora.py", "eval.py", "whisper.py", "sweep.py", "serve.py"],
    )
    def test_recipe_dry_run(self, recipe_name: str) -> None:
        recipe_path = RECIPES_DIR / recipe_name
        assert recipe_path.exists()
        env = dict(os.environ)
        env["PYTHONPATH"] = str(REPO_ROOT / "src")
        proc = subprocess.run(
            [sys.executable, str(recipe_path), "--dry-run"],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )
        assert proc.returncode == 0, proc.stderr
        payload = json.loads(proc.stdout)
        assert payload["recipe"] == recipe_path.stem
        assert "\u2014" not in recipe_path.read_text()

        if recipe_name == "lora.py":
            assert payload["spec"]["persist"] == "100Gi"
            assert "BARGE_CKPT" in payload["cmd"]
        elif recipe_name == "eval.py":
            assert payload["gets"]
        elif recipe_name == "whisper.py":
            assert payload["spec"]["image"] == "python:3.12-slim"
            assert payload["spec"]["setup"] == "pip install -q faster-whisper"
        elif recipe_name == "sweep.py":
            assert len(payload["jobs"]) == 3
        elif recipe_name == "serve.py":
            assert payload["port"] == 8081
            assert "8000" not in recipe_path.read_text()
