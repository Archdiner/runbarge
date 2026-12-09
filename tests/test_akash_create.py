import tempfile
import unittest
from pathlib import Path
from unittest import mock

from base import SRC  # noqa: F401
from test_bids import bid

from barge.backends import akash as akash_mod
from barge.backends.akash import AkashBackend
from barge.backends.base import AttemptFailed, BoxSpec, Phase, Progress
from barge.config import Config
from barge.errors import BootFailed, Cancelled


class FakeConsole:
    def __init__(self, replicas=1):
        self.replicas = replicas
        self.created = 0
        self.deleted: list[str] = []

    def __call__(self, method, path, **kw):
        if method == "POST" and path == "/deployments":
            self.created += 1
            return {"data": {"dseq": str(100 + self.created)}}
        if method == "GET" and path.startswith("/bids"):
            return {"data": [bid("p1", 1000)]}
        if method == "POST" and path == "/leases":
            return {"data": {}}
        if method == "DELETE":
            self.deleted.append(path.rsplit("/", 1)[-1])
            return {"data": {}}
        if method == "GET" and path.startswith("/deployments/"):
            dseq = path.rsplit("/", 1)[-1]
            if dseq in self.deleted:
                return {"data": {"deployment": {"state": "closed"}, "leases": []}}
            service = {"uris": ["box.example"], "available_replicas": self.replicas}
            return {
                "data": {
                    "deployment": {"state": "active"},
                    "leases": [{"state": "active", "status": {"services": {"box": service}}}],
                }
            }
        raise AssertionError(f"unexpected {method} {path}")


class Health:
    def __init__(self, status):
        self.status_code = status

    def json(self):
        return {"boot_id": "b1"}


class CreateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        cfg = Config(api_key="x", state_dir=Path(self.tmp.name), bid_wait_s=0.05)
        cfg.agent_grace_s = 0
        self.backend = AkashBackend(cfg, api_key="x")
        self.console = FakeConsole()
        self.backend.api = self.console
        self.events: list = []
        self.patches = [
            mock.patch.object(akash_mod.time, "sleep", lambda *_: None),
            mock.patch.object(akash_mod.images, "inspect", lambda *_a, **_k: None),
        ]
        for patch in self.patches:
            patch.start()

    def tearDown(self):
        for patch in self.patches:
            patch.stop()
        self.tmp.cleanup()

    def spec(self):
        return BoxSpec(gpu_models=["a100"], max_usd_hr=1.0, retries=2, run_id="i:r")

    def test_ready_box_reports_phases_in_order(self):
        with mock.patch.object(akash_mod.requests, "get", lambda *a, **k: Health(200)):
            handle = self.backend.create(self.spec(), on_event=self.events.append)
        phases = [e.phase for e in self.events if isinstance(e, Progress)]
        self.assertEqual([Phase.BIDDING, Phase.LEASED, Phase.BOOTING], phases)
        self.assertEqual("p1", handle.provider)
        self.assertEqual([], self.console.deleted)

    def test_container_running_without_agent_fails_once_and_blames_the_image(self):
        with (
            mock.patch.object(akash_mod.requests, "get", lambda *a, **k: Health(503)),
            self.assertRaises(BootFailed),
        ):
            self.backend.create(self.spec(), on_event=self.events.append)
        self.assertEqual(1, self.console.created, "an image failure must not try other providers")
        self.assertEqual(["101"], self.console.deleted)
        failed = [e for e in self.events if isinstance(e, AttemptFailed)]
        self.assertEqual(["image"], [e.cause for e in failed])

    def test_stop_request_closes_the_deployment_and_rents_nothing_else(self):
        stops = iter([False, False, False, True])
        self.console.replicas = 0
        with (
            mock.patch.object(akash_mod.requests, "get", lambda *a, **k: Health(503)),
            self.assertRaises(Cancelled),
        ):
            self.backend.create(
                self.spec(), on_event=self.events.append, should_stop=lambda: next(stops, True)
            )
        self.assertEqual(1, self.console.created)
        self.assertEqual(["101"], self.console.deleted)
        self.assertFalse(any(isinstance(e, AttemptFailed) for e in self.events))


if __name__ == "__main__":
    unittest.main()
