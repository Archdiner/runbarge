import tempfile
import threading
import time
import unittest
from pathlib import Path

from base import SRC  # noqa: F401

from barge.backends.base import Offer
from barge.config import Config
from barge.core.inventory import inventory
from barge.core.job import Box
from barge.core.state import State
from barge.sim.account import SimBackend

OFFER = Offer(provider="p1", gpu_model="a100", usd_hr=0.5, raw={"uact": 1030})


class InventorySafetyTest(unittest.TestCase):
    def test_missing_is_not_closed(self):
        found = inventory(
            [{"name": "a", "dseq": "1", "run_id": "i:r", "phase": "open", "created": 0}],
            {"1": "missing"},
            {},
            "i",
            set(),
            time.time(),
        )
        self.assertEqual(found.close_locally, [])

    def test_closed_while_locked_is_not_closed_locally(self):
        found = inventory(
            [{"name": "a", "dseq": "1", "run_id": "i:r", "phase": "open", "created": 0}],
            {"1": "closed"},
            {},
            "i",
            {"i:r"},
            time.time(),
        )
        self.assertEqual(found.close_locally, [])


class StateSafetyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Config(api_key="x", state_dir=Path(self.tmp.name))
        self.cfg.ensure()
        self.state = State(self.cfg)

    def tearDown(self):
        self.tmp.cleanup()

    def test_closed_survives_a_late_writer(self):
        self.state.save("x", {"name": "x", "phase": "leased"})
        self.state.close("x", note="down")
        self.state.update("x", phase="leased", dseq="1")
        data = self.state.load("x")
        self.assertTrue(data.get("closed"))
        self.assertEqual(data["phase"], "leased")

    def test_concurrent_updates_never_raise(self):
        errors = []

        def writer(phase):
            try:
                for _ in range(30):
                    self.state.update("x", phase=phase)
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(f"p{i}",)) for i in range(5)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(errors, [])


class StopRequestTest(unittest.TestCase):
    def test_only_the_down_flag_stops_a_starter(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(api_key="x", state_dir=Path(tmp))
            cfg.ensure()
            box = Box(name="a", cfg=cfg, backend=SimBackend(), gpus=0, hours=1)
            State(cfg).save("a", {"name": "a", "closed": time.time()})
            self.assertFalse(box._stop_requested())
            State(cfg).update("a", cancel=time.time())
            self.assertTrue(box._stop_requested())


class IntentTest(unittest.TestCase):
    def test_intent_is_on_disk_before_create_is_called(self):
        class Checking(SimBackend):
            def create(self, spec, offer=None, on_event=None, should_stop=None):
                state = State(self.cfg)
                if not any(i.get("run_id") == spec.run_id for i in state.intents()):
                    raise AssertionError("create ran before the intent was written")
                return super().create(spec, offer, on_event, should_stop)

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(api_key="x", state_dir=Path(tmp))
            cfg.ensure()
            sim = Checking(offers=[OFFER])
            sim.cfg = cfg
            Box(name="a", cfg=cfg, backend=sim, gpus=1, gpu="a100", max_usd_hr=1.0).open()


class ConcurrentUpTest(unittest.TestCase):
    def test_same_name_rents_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(api_key="x", state_dir=Path(tmp))
            cfg.ensure()
            sim = SimBackend(offers=[OFFER])
            barrier = threading.Barrier(2)
            errors = []

            def opener():
                try:
                    barrier.wait(5)
                    Box(
                        name="same", cfg=cfg, backend=sim, gpus=1, gpu="a100", max_usd_hr=1.0
                    ).open()
                except BaseException as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=opener) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(20)
            self.assertLessEqual(len(sim.deployments), 1)
            self.assertTrue(errors)


if __name__ == "__main__":
    unittest.main()
