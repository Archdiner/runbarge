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


def cfg_at(tmp: str):
    cfg = load_config()
    cfg.state_dir = Path(tmp)
    return cfg


class UpdateTest(unittest.TestCase):
    def test_guides_when_pip_is_missing(self):
        err = io.StringIO()
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch("importlib.util.find_spec", return_value=None),
            mock.patch.object(onboarding.shutil, "which", return_value=None),
            mock.patch.object(onboarding.sys, "prefix", "/opt/venv"),
            mock.patch.object(onboarding, "latest_version", return_value="9.9.9"),
            contextlib.redirect_stderr(err),
        ):
            info = onboarding.update(cfg_at(tmp))
        self.assertEqual(info["exit"], 1)
        self.assertIn("pipx upgrade runbarge", err.getvalue())

    def test_uses_uv_tool_with_no_cache(self):
        calls = []

        def fake_run(command, **kw):
            calls.append(command)
            return mock.Mock(returncode=0)

        out, err = io.StringIO(), io.StringIO()
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch("importlib.util.find_spec", return_value=None),
            mock.patch.object(onboarding.shutil, "which", return_value="/usr/bin/uv"),
            mock.patch.object(onboarding.sys, "prefix", "/home/u/.local/share/uv/tools/runbarge"),
            mock.patch.object(onboarding, "latest_version", return_value="9.9.9"),
            mock.patch.object(onboarding, "installed_version", return_value="9.9.9"),
            mock.patch.object(onboarding.subprocess, "run", fake_run),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            info = onboarding.update(cfg_at(tmp))
        self.assertEqual(info["exit"], 0)
        self.assertTrue(info["updated"])
        self.assertEqual(calls[0], ["uv", "tool", "upgrade", "--no-cache", "runbarge"])
        self.assertIn("running", out.getvalue())

    def test_already_latest_runs_nothing(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(onboarding, "latest_version", return_value="0.0.1"),
            mock.patch.object(onboarding.subprocess, "run") as run,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            info = onboarding.update(cfg_at(tmp))
        self.assertFalse(info["updated"])
        self.assertEqual(info["exit"], 0)
        run.assert_not_called()

    def test_pinned_install_is_not_reported_as_updated(self):
        out = io.StringIO()
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch("importlib.util.find_spec", return_value=None),
            mock.patch.object(onboarding.shutil, "which", return_value="/usr/bin/uv"),
            mock.patch.object(onboarding.sys, "prefix", "/home/u/.local/share/uv/tools/runbarge"),
            mock.patch.object(onboarding, "latest_version", return_value="9.9.9"),
            mock.patch.object(onboarding, "installed_version", return_value="0.1.6"),
            mock.patch.object(onboarding.subprocess, "run", return_value=mock.Mock(returncode=0)),
            contextlib.redirect_stdout(out),
        ):
            info = onboarding.update(cfg_at(tmp))
        self.assertFalse(info["updated"])
        self.assertEqual(info["exit"], 1)
        self.assertIn("may be pinned", out.getvalue())

    def test_check_installs_nothing(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(onboarding, "latest_version", return_value="9.9.9"),
            mock.patch.object(onboarding.subprocess, "run") as run,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            info = onboarding.update(cfg_at(tmp), check=True)
        self.assertTrue(info["update_available"])
        self.assertTrue(info["checked"])
        self.assertEqual(info["exit"], 0)
        run.assert_not_called()


class VersionCheckTest(unittest.TestCase):
    def test_cache_avoids_a_second_request(self):
        calls = []

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b'{"info": {"version": "9.9.9"}}'

        def fake(request, timeout=0):
            calls.append(request)
            return Resp()

        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(onboarding.urllib.request, "urlopen", fake),
            mock.patch.dict(onboarding.os.environ, {"BARGE_NO_UPDATE_CHECK": ""}),
        ):
            self.assertEqual(onboarding.latest_version(cfg_at(tmp)), "9.9.9")
            self.assertEqual(onboarding.latest_version(cfg_at(tmp)), "9.9.9")
        self.assertEqual(len(calls), 1)

    def test_env_disables_the_check(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.dict(onboarding.os.environ, {"BARGE_NO_UPDATE_CHECK": "1"}),
        ):
            self.assertIsNone(onboarding.latest_version(cfg_at(tmp)))


class SessionNoticeTest(unittest.TestCase):
    def test_notice_once_per_session_then_again_for_a_new_session(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(onboarding, "latest_version", return_value="9.9.9"),
            mock.patch.object(onboarding.os, "getsid", return_value=111),
            mock.patch.dict(
                onboarding.os.environ,
                {"BARGE_NO_UPDATE_CHECK": "", "BARGE_SESSION_ID": ""},
            ),
        ):
            cfg = cfg_at(tmp)
            first = onboarding.maybe_notify_update(cfg)
            second = onboarding.maybe_notify_update(cfg)
            self.assertIn("9.9.9", first or "")
            self.assertIsNone(second)
            with mock.patch.object(onboarding.os, "getsid", return_value=222):
                third = onboarding.maybe_notify_update(cfg)
        self.assertIn("9.9.9", third or "")

    def test_no_notice_when_up_to_date_or_disabled(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(onboarding, "latest_version", return_value="0.0.1"),
        ):
            self.assertIsNone(onboarding.maybe_notify_update(cfg_at(tmp)))
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(onboarding, "latest_version", return_value="9.9.9"),
            mock.patch.dict(onboarding.os.environ, {"BARGE_NO_UPDATE_CHECK": "1"}),
        ):
            self.assertIsNone(onboarding.maybe_notify_update(cfg_at(tmp)))

    def test_explicit_session_id_is_honoured(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(onboarding, "latest_version", return_value="9.9.9"),
            mock.patch.dict(
                onboarding.os.environ,
                {"BARGE_NO_UPDATE_CHECK": "", "BARGE_SESSION_ID": "agent-7"},
            ),
        ):
            cfg = cfg_at(tmp)
            self.assertIsNotNone(onboarding.maybe_notify_update(cfg))
            self.assertIsNone(onboarding.maybe_notify_update(cfg))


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
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(onboarding, "key_source", return_value="missing"),
            mock.patch.object(onboarding, "network_ok", return_value=True),
            mock.patch.object(onboarding, "latest_version", return_value=None),
        ):
            result = onboarding.doctor(cfg_at(tmp))
        self.assertTrue(result["network"])
        self.assertFalse(any("cannot reach" in step for step in result["next"]))

    def test_update_notice_does_not_change_next_steps(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(onboarding, "key_source", return_value="missing"),
            mock.patch.object(onboarding, "network_ok", return_value=True),
            mock.patch.object(onboarding, "latest_version", return_value="9.9.9"),
        ):
            result = onboarding.doctor(cfg_at(tmp))
        self.assertTrue(result["update_available"])
        self.assertEqual(result["latest_version"], "9.9.9")
        self.assertEqual(len(result["next"]), 1)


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
