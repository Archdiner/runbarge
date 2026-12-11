import unittest

from barge.kernel.decisions import Offer
from barge.kernel.diagnose import (
    MarketModel,
    Variant,
    diagnose,
    market_from_prices,
    providers_from_api,
)
from barge.kernel.spec import BoxSpec


def model(name, *variants):
    return MarketModel(
        name, tuple(Variant(ram, free, free, price) for ram, free, price in variants)
    )


MARKET = {
    "a100": model("a100", (40, 0, 0.57), (80, 0, 1.07)),
    "h100": model("h100", (80, 10, 2.55)),
    "rtx4090": model("rtx4090", (24, 2, 0.34)),
    "v100": model("v100", (32, 67, 0.20)),
    "gtx1050": model("gtx1050", (2, 1, 0.0)),
}


def spec(**kw):
    base = {"gpu_models": ["a100"], "gpus": 1, "max_usd_hr": 0.6, "mem": "16Gi", "disk": "20Gi"}
    return BoxSpec(**{**base, **kw})


class DiagnoseTest(unittest.TestCase):
    def test_every_case_names_a_reason(self):
        cases = [
            (spec(), [], MARKET),
            (spec(gpu_models=("h100",)), [], MARKET),
            (spec(gpu_models=("v100",)), [], MARKET),
            (spec(gpus=0), [], None),
            (spec(), [], None),
            (spec(), [Offer("p", "a100", 0.9, 0.0)], MARKET),
            (spec(), [Offer("p", "a100", 0.5, 0.0)], MARKET),
        ]
        for case_spec, offers, market in cases:
            found = diagnose(case_spec, offers, {"p"}, market)
            self.assertTrue(found.reasons, f"no reason for {case_spec.gpu_models} {offers}")

    def test_sold_out_model_suggests_nothing_smaller(self):
        found = diagnose(spec(), [], set(), MARKET)
        self.assertIn("no free a100 on the network right now", found.reasons)
        self.assertFalse(any("--gpu" in step for step in found.next_steps), "nothing big enough")

    def test_alternatives_have_at_least_the_memory_asked_for(self):
        found = diagnose(spec(gpu_models=("rtx4090",), max_usd_hr=0.3), [], set(), MARKET)
        self.assertIn("--gpu v100   (67 free with 32Gi, from $0.20/h)", found.next_steps)
        self.assertFalse(any("gtx1050" in step for step in found.next_steps))

    def test_cap_below_market_suggests_the_price_that_works(self):
        found = diagnose(spec(gpu_models=("h100",)), [], set(), MARKET)
        self.assertIn("over your $0.60 cap", found.reasons[0])
        self.assertIn("--max-usd-hr 2.55   (for h100)", found.next_steps)

    def test_free_supply_at_your_price_blames_the_box_size(self):
        found = diagnose(spec(gpu_models=("v100",), mem="64Gi", persist="50Gi"), [], set(), MARKET)
        self.assertIn("larger than what they have free", found.reasons[0])
        self.assertIn(
            "drop --persist   (fewer providers offer persistent storage)", found.next_steps
        )
        self.assertIn("--mem 32Gi", found.next_steps)

    def test_offers_over_the_cap_say_the_price_to_use(self):
        found = diagnose(spec(), [Offer("p", "a100", 0.613, 0.0)], set(), MARKET)
        self.assertEqual(["--max-usd-hr 0.62"], found.next_steps)

    def test_offers_under_the_cap_from_denied_providers_say_so(self):
        found = diagnose(spec(), [Offer("slow", "a100", 0.49, 0.0)], {"slow"}, MARKET)
        self.assertIn("already tried in this run: slow", found.reasons[0])

    def test_market_payload_sums_variants_of_a_model(self):
        payload = {
            "models": [
                {
                    "vendor": "nvidia",
                    "model": "a100",
                    "availability": {"total": 2, "available": 1},
                    "price": {"min": 0.57},
                },
                {
                    "vendor": "nvidia",
                    "model": "a100",
                    "availability": {"total": 119, "available": 65},
                    "price": {"min": 1.07},
                },
            ]
        }
        a100 = market_from_prices(payload)["a100"]
        self.assertEqual(66, a100.free)
        self.assertEqual(0.57, a100.cheapest().min_usd_hr)

    def test_big_card_alternatives_use_the_big_variant_price(self):
        market = {
            "h100": model("h100", (80, 10, 2.55)),
            "a100": model("a100", (40, 1, 0.57), (80, 65, 1.07)),
        }
        found = diagnose(spec(gpu_models=("h100",), max_usd_hr=1.2), [], set(), market)
        self.assertIn("--gpu a100   (65 free with 80Gi, from $1.07/h)", found.next_steps)

    def test_market_payload_reads_memory(self):
        payload = {"models": [{"model": "a100", "ram": "80Gi", "availability": {"available": 1}}]}
        self.assertEqual(80.0, market_from_prices(payload)["a100"].ram_gi)

    def test_vram_qualified_gpu_surfaces_untagged_and_other_vram_variants(self):
        market = {
            "a100": model("a100", (0, 1, 0.61), (80, 4, 1.15)),
        }
        found = diagnose(spec(gpu_models=("a100:40Gi",), max_usd_hr=1.0), [], set(), market)
        msg = found.message()
        self.assertIn("0 free a100:40Gi", msg)
        self.assertIn("1 untagged a100 (ram_gi=null)", msg)
        self.assertIn("4 a100:80Gi", msg)
        self.assertTrue(any(step.startswith("--gpu a100") for step in found.next_steps))

    def test_provider_capacity_hints_report_largest_free_tuple_and_cpu(self):
        raw_providers = [
            {
                "owner": "akash1small",
                "isOnline": True,
                "featPersistentStorage": False,
                "gpuModels": [{"vendor": "nvidia", "model": "a100", "ram": None}],
                "stats": {
                    "gpu": {"available": 1},
                    "cpu": {"available": 4000},
                    "memory": {"available": 16 * 1024**3},
                    "storage": {
                        "ephemeral": {"available": 30 * 1024**3},
                        "persistent": {"available": 0},
                    },
                },
            }
        ]
        provs = providers_from_api(raw_providers)
        market = {"a100": model("a100", (0, 1, 0.61))}
        req = spec(
            gpu_models=("a100",),
            cpu=8.0,
            mem="48Gi",
            disk="60Gi",
            persist="20Gi",
            max_usd_hr=1.0,
        )
        found = diagnose(req, [], set(), market, provs)
        msg = found.message()
        self.assertIn("gpus=1, cpu=4, mem=16Gi, disk=30Gi, persist=none", msg)
        self.assertIn("--cpu 4 --mem 16Gi --disk 30Gi (drop --persist)", found.next_steps)

    def test_cpu_only_capacity_hints_include_cpu_only_providers(self):
        raw_providers = [
            {
                "owner": "akash1cpuonly",
                "isOnline": True,
                "featPersistentStorage": False,
                "gpuModels": [],
                "stats": {
                    "gpu": {"available": 0},
                    "cpu": {"available": 2000},
                    "memory": {"available": 8 * 1024**3},
                    "storage": {
                        "ephemeral": {"available": 20 * 1024**3},
                        "persistent": {"available": 0},
                    },
                },
            }
        ]
        provs = providers_from_api(raw_providers)
        req = spec(gpus=0, gpu_models=(), cpu=8.0, mem="16Gi", disk="40Gi", max_usd_hr=0.5)
        found = diagnose(req, [], set(), None, provs)
        self.assertIn("cpu=2, mem=8Gi, disk=20Gi", found.message())
        self.assertIn("--cpu 2 --mem 8Gi --disk 20Gi", found.next_steps)


if __name__ == "__main__":
    unittest.main()
