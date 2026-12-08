import os
import tempfile
import unittest

from base import SRC  # noqa: F401

from barge.box import agent


class PathTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = agent.ROOT
        agent.ROOT = os.path.realpath(self.tmp.name)

    def tearDown(self):
        agent.ROOT = self.old
        self.tmp.cleanup()

    def test_relative_and_prefixed(self):
        self.assertEqual(agent.safe("a/b"), agent.safe(agent.ROOT + "/a/b"))
        self.assertEqual(agent.safe(""), agent.ROOT)
        self.assertEqual(agent.safe("."), agent.ROOT)
        old = agent.ROOT
        agent.ROOT = "/w"
        try:
            self.assertEqual(agent.safe("/w/a/b"), "/w/a/b")
        finally:
            agent.ROOT = old

    def test_escape_is_rejected(self):
        for bad in ("../x", "../../etc/passwd", "a/../../x", "..%2f..", "%2e%2e/%2e%2e", "a\x00b"):
            with self.assertRaises(ValueError):
                agent.safe(bad)


if __name__ == "__main__":
    unittest.main()
