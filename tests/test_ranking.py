import random
import unittest

from base import SRC  # noqa: F401

from barge.backends.base import Offer
from barge.core.decisions import (
    ProviderHistory,
    choose_offer,
    provider_history,
    rank_offers,
)

IMG = "vllm/vllm-openai:v0.35.0"
NOW = 1_800_000_000.0


def offer(provider, usd):
    return Offer(provider=provider, gpu_model="a100", usd_hr=usd)


class RankTest(unittest.TestCase):
    def test_cap_and_deny_hold_whatever_the_history_says(self):
        rng = random.Random(7)
        for _ in range(2000):
            offers = [offer(f"p{i}", round(rng.uniform(0.1, 2.0), 2)) for i in range(6)]
            deny = {f"p{i}" for i in range(6) if rng.random() < 0.3}
            history = {
                f"p{i}": ProviderHistory(
                    started=rng.randint(0, 3), failed_last=rng.random() < 0.4, boot_s=60.0
                )
                for i in range(6)
                if rng.random() < 0.6
            }
            cap = rng.uniform(0.2, 1.5)
            chosen = choose_offer(offers, cap, deny, None, history)
            usable = [o for o in offers if o.usd_hr <= cap and o.provider not in deny]
            if not usable:
                self.assertIsNone(chosen)
                continue
            self.assertIsNotNone(chosen)
            self.assertLessEqual(chosen.usd_hr, cap + 1e-9)
            self.assertNotIn(chosen.provider, deny)
            healthy = [
                o for o in usable if not history.get(o.provider, ProviderHistory()).failed_last
            ]
            floor = min(o.usd_hr for o in (healthy or usable))
            self.assertLessEqual(chosen.usd_hr, floor * 1.25 + 1e-9)

    def test_provider_that_failed_this_image_goes_last(self):
        history = {"cheap": ProviderHistory(failed_last=True)}
        chosen = choose_offer(
            [offer("cheap", 0.49), offer("other", 0.60)], 1.0, set(), None, history
        )
        self.assertEqual("other", chosen.provider)

    def test_failed_provider_is_still_used_when_it_is_the_only_one(self):
        history = {"cheap": ProviderHistory(failed_last=True)}
        chosen = choose_offer([offer("cheap", 0.49)], 1.0, set(), None, history)
        self.assertEqual("cheap", chosen.provider)

    def test_warm_provider_wins_within_a_quarter_of_the_cheapest(self):
        history = {"warm": ProviderHistory(started=2, boot_s=90.0)}
        offers = [offer("cold", 0.50), offer("warm", 0.60)]
        self.assertEqual("warm", choose_offer(offers, 1.0, set(), None, history).provider)

    def test_warm_provider_loses_when_much_more_expensive(self):
        history = {"warm": ProviderHistory(started=2)}
        offers = [offer("cold", 0.50), offer("warm", 0.70)]
        self.assertEqual("cold", choose_offer(offers, 1.0, set(), None, history).provider)

    def test_no_history_means_cheapest_first(self):
        ranked = rank_offers([offer("b", 0.7), offer("a", 0.5)], 1.0, set())
        self.assertEqual(["a", "b"], [o.provider for o in ranked])


class HistoryTest(unittest.TestCase):
    def rows(self, *items):
        base = {"image": IMG, "closed": NOW - 3600, "kind": "box", "start_failed": False}
        return [{**base, **item} for item in items]

    def test_image_failures_do_not_count_against_the_provider(self):
        rows = self.rows(
            {"provider": "p1", "kind": "attempt", "start_failed": True, "cause": "image"}
        )
        self.assertEqual({}, provider_history(rows, IMG, NOW))

    def test_provider_failure_marks_it(self):
        rows = self.rows(
            {"provider": "p1", "kind": "attempt", "start_failed": True, "cause": "provider"}
        )
        self.assertTrue(provider_history(rows, IMG, NOW)["p1"].failed_last)

    def test_a_later_success_clears_the_failure(self):
        rows = self.rows(
            {"provider": "p1", "kind": "attempt", "start_failed": True, "closed": NOW - 7200},
            {"provider": "p1", "boot_s": 120.0},
        )
        past = provider_history(rows, IMG, NOW)["p1"]
        self.assertFalse(past.failed_last)
        self.assertEqual(1, past.started)
        self.assertEqual(120.0, past.boot_s)

    def test_other_images_and_old_rows_are_ignored(self):
        rows = self.rows(
            {"provider": "p1", "image": "other:1"},
            {"provider": "p2", "closed": NOW - 30 * 86400},
        )
        self.assertEqual({}, provider_history(rows, IMG, NOW))

    def test_cancelled_starts_do_not_count_against_the_provider(self):
        rows = self.rows({"provider": "p1", "start_failed": True, "note": "closed while starting"})
        self.assertEqual({}, provider_history(rows, IMG, NOW))


if __name__ == "__main__":
    unittest.main()
