import unittest
from unittest import mock

from base import SRC  # noqa: F401

from skygpu.backends.akash import AkashBackend
from skygpu.backends.base import BoxSpec
from skygpu.config import Config


def bid(provider, uact, model="a100"):
    return {
        "bid": {
            "id": {"provider": provider, "gseq": 1, "oseq": 1, "dseq": "1"},
            "price": {"amount": str(uact), "denom": "uact"},
            "state": "open",
            "resources_offer": [
                {"resources": {"gpu": {"attributes": [{"key": f"vendor/nvidia/model/{model}"}]}}}
            ],
        }
    }


class BidTest(unittest.TestCase):
    def setUp(self):
        self.backend = AkashBackend(Config(api_key="x"), api_key="x")
        self.backend.api = lambda *a, **k: {"data": [bid("b", 3241), bid("a", 1052)]}

    def test_parses_and_sorts(self):
        with mock.patch("skygpu.backends.akash.time.sleep", lambda *_: None):
            offers = self.backend.bids("1", wait=0.01, want=1)
        self.assertEqual([o.provider for o in offers], ["a", "b"])
        self.assertAlmostEqual(offers[0].usd_hr, 0.505, places=3)
        self.assertEqual(offers[0].gpu_model, "a100")
        self.assertEqual(offers[0].raw["gseq"], 1)

    def test_cpu_bid_has_no_gpu_model(self):
        self.backend.api = lambda *a, **k: {
            "data": [
                {
                    "bid": {
                        "id": {"provider": "cpu", "gseq": 1, "oseq": 1},
                        "price": {"amount": "6"},
                        "state": "open",
                        "resources_offer": [{"resources": {}}],
                    }
                }
            ]
        }
        with mock.patch("skygpu.backends.akash.time.sleep", lambda *_: None):
            offers = self.backend.bids("1", wait=0.01, want=1)
        self.assertEqual(offers[0].gpu_model, "cpu")

    def test_deny_and_cap_filter(self):
        spec = BoxSpec(max_usd_hr=1.0, deny_providers=["bad"])
        self.assertEqual(self.backend._deny(spec), {"bad"})
        self.assertAlmostEqual(self.backend._usd(2083), 1.0, places=3)


if __name__ == "__main__":
    unittest.main()
