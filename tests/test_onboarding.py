import contextlib
import io
import unittest
from unittest import mock

from base import SRC  # noqa: F401

from barge import onboarding


class UpdateTest(unittest.TestCase):
    def test_update_guides_when_pip_is_missing(self):
        err = io.StringIO()
        with (
            mock.patch("importlib.util.find_spec", return_value=None),
            mock.patch.object(onboarding.shutil, "which", return_value=None),
            mock.patch.object(onboarding.sys, "prefix", "/opt/venv"),
            contextlib.redirect_stderr(err),
        ):
            rc = onboarding.update()
        self.assertEqual(rc, 1)
        self.assertIn("pipx upgrade runbarge", err.getvalue())

    def test_update_uses_uv_tool(self):
        calls = []

        def fake_run(command, **kw):
            calls.append(command)
            return mock.Mock(returncode=0)

        with (
            mock.patch("importlib.util.find_spec", return_value=None),
            mock.patch.object(onboarding.shutil, "which", return_value="/usr/bin/uv"),
            mock.patch.object(onboarding.sys, "prefix", "/home/u/.local/share/uv/tools/runbarge"),
            mock.patch.object(onboarding.subprocess, "run", fake_run),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            rc = onboarding.update()
        self.assertEqual(rc, 0)
        self.assertEqual(calls[0], ["uv", "tool", "upgrade", "runbarge"])


if __name__ == "__main__":
    unittest.main()
