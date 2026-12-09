import tempfile
import threading
import time
import unittest
from pathlib import Path

from base import SRC  # noqa: F401

from barge.backends.base import Offer
from barge.config import Config
from barge.core import ledger
from barge.core.job import Box
from barge.core.state import State
from barge.errors import Cancelled
from barge.sim.account import SimBackend

OFFER = Offer(provider="p1", gpu_model="a100", usd_hr=0.5, raw={"uact": 1030})


class StartingBoxTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Config(api_key="x", state_dir=Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def start_hanging(self, sim: SimBackend, name: str = "b1") -> tuple[threading.Thread, list]:
        errors: list[BaseException] = []

        def opener():
            try:
                Box(name, cfg=self.cfg, backend=sim, gpus=1, gpu="a100", max_usd_hr=1.0).open()
            except BaseException as exc:
                errors.append(exc)

        thread = threading.Thread(target=opener)
        thread.start()
        deadline = time.time() + 5
        while not sim.hanging and time.time() < deadline:
            time.sleep(0.01)
        self.assertTrue(sim.hanging, "box never reached the leased-and-booting state")
        return thread, errors

    def test_record_shows_phase_provider_and_price_while_starting(self):
        sim = SimBackend(offers=[OFFER], hang=True)
        thread, _ = self.start_hanging(sim)
        record = State(self.cfg).load("b1")
        self.assertEqual("leased", record["phase"])
        self.assertEqual("p1", record["provider"])
        self.assertEqual(0.5, record["usd_hr"])
        self.assertEqual(1030, record["uact"])
        self.assertTrue(record["dseq"])
        Box.stop_starting("b1", cfg=self.cfg, backend=sim)
        thread.join(5)

    def test_down_on_a_starting_box_closes_it_and_stops_the_starter(self):
        sim = SimBackend(offers=[OFFER], hang=True)
        thread, errors = self.start_hanging(sim)
        dseq = State(self.cfg).load("b1")["dseq"]

        result = Box.stop_starting("b1", cfg=self.cfg, backend=sim)

        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(1, len(errors))
        self.assertIsInstance(errors[0], Cancelled)
        self.assertTrue(result["closed"])
        self.assertEqual("closed", sim.deployment_state(dseq))
        self.assertEqual([], sim.list_active(), "no deployment may stay open")
        self.assertEqual(1, sim.seq, "a cancelled start must not try another provider")
        self.assertTrue(State(self.cfg).load("b1")["closed"])
        rows = [r for r in ledger.read(self.cfg.ledger_path) if r.get("dseq") == dseq]
        self.assertEqual(1, len(rows), "exactly one cost row for the cancelled box")
        self.assertEqual("closed while starting", rows[0]["note"])

    def test_down_twice_is_harmless(self):
        sim = SimBackend(offers=[OFFER], hang=True)
        thread, _ = self.start_hanging(sim)
        Box.stop_starting("b1", cfg=self.cfg, backend=sim)
        thread.join(5)
        again = Box.stop_starting("b1", cfg=self.cfg, backend=sim)
        self.assertTrue(again["already"])
        self.assertEqual(1, len(ledger.read(self.cfg.ledger_path)))

    def test_name_is_reusable_after_a_cancelled_start(self):
        sim = SimBackend(offers=[OFFER], hang=True)
        thread, _ = self.start_hanging(sim)
        Box.stop_starting("b1", cfg=self.cfg, backend=sim)
        thread.join(5)
        sim.hang = False
        box = Box("b1", cfg=self.cfg, backend=sim, gpus=1, gpu="a100", max_usd_hr=1.0).open()
        self.assertEqual("open", State(self.cfg).load("b1")["phase"])
        box.close()

    def test_failed_attempt_is_billed_to_the_ledger_with_its_provider(self):
        sim = SimBackend(offers=[OFFER], fail_starts=1)
        box = Box("b2", cfg=self.cfg, backend=sim, gpus=1, gpu="a100", max_usd_hr=1.0).open()
        box.close()
        rows = ledger.read(self.cfg.ledger_path)
        attempts = [r for r in rows if r["kind"] == "attempt"]
        self.assertEqual(1, len(attempts))
        self.assertEqual("p1", attempts[0]["provider"])
        self.assertTrue(attempts[0]["start_failed"])
        self.assertEqual(2, len(rows), "one attempt row plus one box row")


class TrialSim(SimBackend):
    def funding(self):
        return "trial"


class ReceiptTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Config(api_key="x", state_dir=Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_receipt_shows_raw_price_and_who_paid(self):
        box = Box("r1", cfg=self.cfg, backend=TrialSim(offers=[OFFER]), gpus=1, gpu="a100")
        box.open()
        box.close()
        self.assertEqual(1030, box.receipt["uact_per_block"])
        self.assertEqual(self.cfg.block_seconds, box.receipt["block_seconds"])
        self.assertEqual("trial", box.receipt["funding"])

    def test_unknown_funding_is_said_out_loud(self):
        box = Box("r2", cfg=self.cfg, backend=SimBackend(offers=[OFFER]), gpus=1, gpu="a100")
        box.open()
        box.close()
        self.assertEqual("unknown", box.receipt["funding"])


if __name__ == "__main__":
    unittest.main()
