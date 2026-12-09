import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from base import SRC  # noqa: F401

from barge.cli import strip_json

ROOT = Path(__file__).resolve().parents[1]


class StripJsonTest(unittest.TestCase):
    def test_json_before_the_verb(self):
        raw, wants = strip_json(["--json", "ls"])
        self.assertEqual(raw, ["ls"])
        self.assertTrue(wants)

    def test_json_after_the_verb(self):
        raw, wants = strip_json(["ls", "--json"])
        self.assertEqual(raw, ["ls"])
        self.assertTrue(wants)

    def test_json_after_double_dash_is_the_jobs_argument(self):
        raw, wants = strip_json(["run", "--", "python", "x.py", "--json"])
        self.assertEqual(raw, ["run", "--", "python", "x.py", "--json"])
        self.assertFalse(wants)
        self.assertEqual(raw[-1], "--json")


class CliContractTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name)
        (self.state / "boxes").mkdir()
        (self.state / "boxes" / "dead.json").write_text(
            json.dumps(
                {
                    "name": "dead",
                    "dseq": "1",
                    "run_id": "i:r",
                    "created": 1,
                    "closed": 2,
                    "url": "",
                    "phase": "creating",
                    "note": "start failed: BootFailed",
                    "spec": {},
                }
            )
        )

    def tearDown(self):
        self.tmp.cleanup()

    def barge(self, *args, stdin=None):
        env = {
            **os.environ,
            "PYTHONPATH": f"{ROOT / 'src'}:{ROOT / 'tests'}",
            "BARGE_STATE_DIR": str(self.state),
            "BARGE_NO_UPDATE_CHECK": "1",
        }
        return subprocess.run(
            [sys.executable, "-m", "barge", *args],
            cwd=ROOT,
            env=env,
            input=stdin,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def test_files_verb_exists(self):
        result = self.barge("files", "--help")
        self.assertEqual(result.returncode, 0)

    def test_status_is_text_by_default_and_one_json_document(self):
        text = self.barge("status", "dead")
        self.assertEqual(text.returncode, 0)
        self.assertIn("state     closed", text.stdout)
        self.assertIn("BootFailed", text.stdout)
        data = self.barge("status", "dead", "--json")
        self.assertEqual(data.returncode, 0)
        self.assertEqual(json.loads(data.stdout)["state"], "closed")

    def test_second_down_says_already_closed(self):
        result = self.barge("down", "dead")
        self.assertEqual(result.returncode, 0)
        self.assertIn("already closed", result.stdout)

    def test_jobs_json_is_one_document_with_no_open_boxes(self):
        result = self.barge("jobs", "--json")
        self.assertEqual(result.returncode, 0)
        data = json.loads(result.stdout)
        self.assertEqual(data["boxes"], {})
        self.assertEqual(data["errors"], {})

    def test_uninstall_without_yes_is_not_success(self):
        result = self.barge("uninstall")
        self.assertEqual(result.returncode, 2)
        self.assertIn("--yes", result.stdout + result.stderr)

    def test_login_without_a_terminal_is_a_clean_error(self):
        env = {
            **os.environ,
            "PYTHONPATH": f"{ROOT / 'src'}:{ROOT / 'tests'}",
            "BARGE_STATE_DIR": str(self.state),
            "BARGE_NO_UPDATE_CHECK": "1",
        }
        env.pop("AKASH_API_KEY", None)
        result = subprocess.run(
            [sys.executable, "-m", "barge", "login"],
            cwd=ROOT,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("login needs a terminal", result.stderr)


if __name__ == "__main__":
    unittest.main()
