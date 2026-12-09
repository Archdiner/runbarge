import unittest

from base import SRC  # noqa: F401

from barge.core.pricing import uact_for_usd_hr, usd_hr, worst_case_usd


class PricingTest(unittest.TestCase):
    def test_observed_bids(self):
        self.assertAlmostEqual(usd_hr(1052), 0.650, places=3)
        self.assertAlmostEqual(usd_hr(3241), 2.001, places=3)
        self.assertAlmostEqual(usd_hr(5330), 3.291, places=3)
        self.assertAlmostEqual(usd_hr(3), 0.0019, places=4)

    def test_ceiling_round_trip(self):
        for rate in (0.05, 0.5, 1.0, 2.56):
            uact = uact_for_usd_hr(rate)
            self.assertAlmostEqual(usd_hr(uact), rate, delta=0.002)

    def test_worst_case(self):
        self.assertAlmostEqual(worst_case_usd(0.5, 3), 1.5)


if __name__ == "__main__":
    unittest.main()
