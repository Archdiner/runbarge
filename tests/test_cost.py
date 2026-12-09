import unittest

from base import SRC  # noqa: F401

from barge.core.ledger import spend_summary

NOW = 1_800_000_000.0


def row(**kw):
    base = {"id": "b", "kind": "box", "dseq": "", "est_cost_usd": 0.0, "closed": NOW - 60}
    return {**base, **kw}


class SpendSummaryTest(unittest.TestCase):
    def test_never_ready_attempts_count_toward_today(self):
        rows = [
            row(kind="attempt", dseq="d1", est_cost_usd=0.17, start_failed=True),
            row(dseq="d2", est_cost_usd=0.02),
        ]
        out = spend_summary(rows, [], NOW)
        self.assertEqual(0.19, out["today_usd"])
        self.assertEqual(0.17, out["never_ready_usd"])

    def test_akash_billed_amount_replaces_the_estimate(self):
        rows = [row(dseq="d1", est_cost_usd=0.10)]
        out = spend_summary(rows, [], NOW, actual={"d1": 0.13})
        self.assertEqual(0.13, out["today_usd"])
        self.assertEqual(0.13, out["items"][0]["actual_usd"])

    def test_open_boxes_add_what_they_have_spent_so_far(self):
        live = [{"name": "b3", "phase": "leased", "usd_hr": 0.6, "leased_at": NOW - 1800}]
        out = spend_summary([], live, NOW)
        self.assertEqual(0.3, out["open"][0]["so_far_usd"])
        self.assertEqual(0.3, out["today_usd"])

    def test_account_totals_come_from_akash_days(self):
        out = spend_summary([], [], NOW, account_days={"2027-01-15": 0.56, "2027-01-14": 7.37})
        self.assertEqual(0.56, out["account_today_usd"])
        self.assertEqual(7.93, out["account_week_usd"])

    def test_rows_older_than_a_week_are_left_out(self):
        rows = [row(est_cost_usd=5.0, closed=NOW - 8 * 86400)]
        out = spend_summary(rows, [], NOW)
        self.assertEqual(0.0, out["week_usd"])
        self.assertEqual([], out["items"])

    def test_week_includes_earlier_days_but_today_does_not(self):
        rows = [row(est_cost_usd=1.0, closed=NOW - 3 * 86400), row(est_cost_usd=0.5)]
        out = spend_summary(rows, [], NOW)
        self.assertEqual(0.5, out["today_usd"])
        self.assertEqual(1.5, out["week_usd"])


if __name__ == "__main__":
    unittest.main()
