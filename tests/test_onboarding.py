import contextlib
import io
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from base import SRC  # noqa: F401

from barge import onboarding
from barge.config import load_config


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
        self.assertEqual(calls[0], ["uv", "tool", "upgrade", "--no-cache", "runbarge"])


class DoctorTest(unittest.TestCase):
    def test_network_is_ok_when_the_api_replies_401(self):
        err = urllib.error.HTTPError("https://x", 401, "no", {}, None)
        with mock.patch.object(onboarding.urllib.request, "urlopen", side_effect=err):
            self.assertTrue(onboarding.network_ok())

    def test_network_is_down_when_offline(self):
        err = urllib.error.URLError("down")
        with mock.patch.object(onboarding.urllib.request, "urlopen", side_effect=err):
            self.assertFalse(onboarding.network_ok())

    def test_missing_key_does_not_blame_the_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config()
            cfg.state_dir = Path(tmp)
            with (
                mock.patch.object(onboarding, "key_source", return_value="missing"),
                mock.patch.object(onboarding, "network_ok", return_value=True),
            ):
                result = onboarding.doctor(cfg)
        self.assertTrue(result["network"])
        self.assertFalse(any("cannot reach" in step for step in result["next"]))


class SkillInstallTest(unittest.TestCase):
    def test_opencode_layout_is_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "opencode"
            (root / "skills").mkdir(parents=True)
            written = onboarding.skill_install(root)
            self.assertTrue((root / "skills" / "barge" / "SKILL.md").exists())
            self.assertIn("opencode", written)


if __name__ == "__main__":
    unittest.main()
