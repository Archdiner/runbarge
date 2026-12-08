import unittest

from base import SRC  # noqa: F401

from skygpu.core.pricing import uact_for_usd_hr, usd_hr, worst_case_usd


class PricingTest(unittest.TestCase):
    def test_observed_bids(self):
        self.assertAlmostEqual(usd_hr(1052), 0.505, places=3)
        self.assertAlmostEqual(usd_hr(3241), 1.556, places=3)
        self.assertAlmostEqual(usd_hr(5330), 2.558, places=3)
        self.assertAlmostEqual(usd_hr(3), 0.0014, places=4)

    def test_ceiling_round_trip(self):
        for rate in (0.05, 0.5, 1.0, 2.56):
            uact = uact_for_usd_hr(rate)
            self.assertAlmostEqual(usd_hr(uact), rate, delta=0.002)

    def test_worst_case(self):
        self.assertAlmostEqual(worst_case_usd(0.5, 3), 1.5)


if __name__ == "__main__":
    unittest.main()
