import tempfile
import unittest
from pathlib import Path

from base import SRC  # noqa: F401

from barge.config import load_config
from barge.core import ledger as ledger_mod
from barge.core.state import State


class StateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = load_config()
        self.cfg.state_dir = Path(self.tmp.name)
        self.cfg.ensure()

    def tearDown(self):
        self.tmp.cleanup()

    def test_round_trip_and_mode(self):
        state = State(self.cfg)
        state.save("a", {"dseq": "1", "url": "https://x", "token": "t"})
        self.assertEqual(state.load("a")["dseq"], "1")
        self.assertEqual(oct(state.path("a").stat().st_mode & 0o777), "0o600")

    def test_bad_name(self):
        with self.assertRaises(ValueError):
            State(self.cfg).path("../x")


class LedgerTest(unittest.TestCase):
    def test_stats(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ledger.jsonl"
            base = {
                "created": 1000.0,
                "ready_after_s": 120,
                "usd_hr": 0.5,
                "escrow_transferred_act": None,
            }
            ledger_mod.append(
                path,
                {
                    **base,
                    "id": "a",
                    "provider": "good",
                    "gpu": "a100",
                    "restarts": 0,
                    "start_failed": False,
                    "closed": 4600.0,
                    "est_cost_usd": 0.5,
                    "exit": 0,
                },
            )
            ledger_mod.append(
                path,
                {
                    **base,
                    "id": "b",
                    "provider": "good",
                    "gpu": "a100",
                    "restarts": 1,
                    "start_failed": False,
                    "closed": 4600.0,
                    "est_cost_usd": 0.5,
                    "exit": 0,
                },
            )
            ledger_mod.append(
                path,
                {
                    **base,
                    "id": "c",
                    "provider": "bad",
                    "gpu": "a100",
                    "restarts": 8,
                    "start_failed": True,
                    "closed": 1000.0,
                    "est_cost_usd": 0.0,
                    "exit": None,
                },
            )
            stats = {s["provider"]: s for s in ledger_mod.provider_stats(ledger_mod.read(path))}
            self.assertEqual(stats["good"]["boxes"], 2)
            self.assertEqual(stats["good"]["restart_per_hour"], 0.5)
            self.assertEqual(stats["bad"]["start_failed"], 1)
            self.assertGreater(stats["good"]["start_rate"], stats["bad"]["start_rate"])


if __name__ == "__main__":
    unittest.main()
