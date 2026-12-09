import unittest

from base import SRC  # noqa: F401

from barge.core.inventory import inventory

NOW = 1_800_000_000.0


def rec(name, **kw):
    base = {"name": name, "dseq": f"d-{name}", "run_id": f"me:{name}", "created": NOW - 600}
    return {**base, **kw}


class InventoryTest(unittest.TestCase):
    def test_record_closed_on_akash_is_freed_not_shown(self):
        found = inventory([rec("old", phase="leased")], {"d-old": "closed"}, {}, "me", set(), NOW)
        self.assertEqual(["old"], found.close_locally)
        self.assertEqual([], found.rows)

    def test_missing_from_the_active_list_alone_never_closes_a_record(self):
        found = inventory([rec("b", phase="open", url="u")], {}, {}, "me", set(), NOW)
        self.assertEqual([], found.close_locally)
        self.assertEqual("this machine", found.rows[0].owner)

    def test_starting_box_names_its_process_or_says_it_is_gone(self):
        records = [rec("a", phase="leased", pid=4121), rec("b", phase="booting", pid=7)]
        chain = {"d-a": "active", "d-b": "active"}
        found = inventory(records, chain, {}, "me", {"me:a"}, NOW)
        owners = {r.name: r.owner for r in found.rows}
        self.assertEqual("this machine, pid 4121", owners["a"])
        self.assertEqual("this machine, starting process is gone", owners["b"])

    def test_own_box_is_never_listed_as_someone_elses(self):
        found = inventory(
            [rec("a", phase="leased")], {"d-a": "active"}, {"d-a": "me:a"}, "me", set(), NOW
        )
        self.assertEqual(1, len(found.rows))
        self.assertEqual("a", found.rows[0].name)

    def test_other_deployments_are_labelled_by_their_tag(self):
        tags = {"x1": "other:run", "x2": "", "x3": "me:lost"}
        found = inventory([], {}, tags, "me", set(), NOW)
        owners = {r.dseq: r.owner for r in found.rows}
        self.assertEqual("another barge install", owners["x1"])
        self.assertEqual("not barge", owners["x2"])
        self.assertEqual("this barge install, no local record", owners["x3"])

    def test_spend_so_far_uses_the_lease_time(self):
        record = rec("a", phase="booting", usd_hr=0.6, leased_at=NOW - 3600)
        found = inventory([record], {"d-a": "active"}, {}, "me", set(), NOW)
        self.assertEqual(0.6, found.rows[0].spent_usd)


if __name__ == "__main__":
    unittest.main()
