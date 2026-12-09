import unittest

from base import SRC  # noqa: F401

from barge.core.version import is_newer, parse


class VersionTest(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(parse("0.1.4"), (0, 1, 4))
        self.assertEqual(parse("v0.2.10"), (0, 2, 10))
        self.assertEqual(parse("0.1.0rc1"), (0, 1, 0))
        self.assertEqual(parse(""), (0,))

    def test_newer(self):
        self.assertTrue(is_newer("0.1.10", "0.1.9"))
        self.assertTrue(is_newer("0.2.0", "0.1.99"))
        self.assertTrue(is_newer("1.0", "0.9.9"))
        self.assertFalse(is_newer("0.1.4", "0.1.4"))
        self.assertFalse(is_newer("0.1.3", "0.1.4"))
        self.assertFalse(is_newer("0.1.0rc1", "0.1.0"))


if __name__ == "__main__":
    unittest.main()
