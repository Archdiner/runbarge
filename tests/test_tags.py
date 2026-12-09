import unittest

from base import SRC  # noqa: F401

from barge.core.tags import UNKNOWN_TAG, placement_name, tag_from_sdl

INSTALL = "3bcd11dfe76a0af2"
RUN = "cfa72bf273e286b7"


class TagTest(unittest.TestCase):
    def test_placement_name_carries_the_run_id(self):
        self.assertEqual(placement_name(f"{INSTALL}:{RUN}"), f"dcloud-{INSTALL}-{RUN}")
        self.assertEqual(placement_name("quote-abc"), "dcloud")
        self.assertEqual(placement_name(""), "dcloud")

    def test_visible_env_wins(self):
        sdl = f"env:\n  - BARGE_RUN_ID={INSTALL}:{RUN}\n"
        self.assertEqual(tag_from_sdl(sdl), f"{INSTALL}:{RUN}")

    def test_redacted_env_falls_back_to_the_placement(self):
        sdl = (
            "env:\n  - BARGE_RUN_ID=ac-secret://abc\n"
            f"profiles:\n  placement:\n    dcloud-{INSTALL}-{RUN}:\n"
        )
        self.assertEqual(tag_from_sdl(sdl), f"{INSTALL}:{RUN}")

    def test_redacted_without_a_placement_is_unknown(self):
        sdl = "env:\n  - BARGE_RUN_ID=ac-secret://abc\nprofiles:\n  placement:\n    dcloud:\n"
        self.assertEqual(tag_from_sdl(sdl), UNKNOWN_TAG)

    def test_redacted_quote_is_unknown(self):
        sdl = "env:\n  - BARGE_RUN_ID=ac-secret://abc\n"
        self.assertEqual(tag_from_sdl(sdl), UNKNOWN_TAG)

    def test_no_tag_at_all(self):
        self.assertEqual(tag_from_sdl("env: []\n"), "")


if __name__ == "__main__":
    unittest.main()
