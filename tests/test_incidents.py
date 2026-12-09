import io
import tempfile
import time
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

from base import SRC  # noqa: F401

from barge.backends import akash as akash_mod
from barge.backends.akash import AkashBackend, boot_verdict
from barge.backends.base import BoxSpec, Handle
from barge.config import Config
from barge.core.job import Box, Job, _clock
from barge.core.state import State
from barge.core.tags import UNKNOWN_TAG
from barge.errors import BargeError, BoxError
from barge.sim.account import SimBackend

INSTALL = "3bcd11dfe76a0af2"
RUN = "cfa72bf273e286b7"


class IncidentTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Config(api_key="x", state_dir=Path(self.tmp.name))
        self.cfg.ensure()

    def tearDown(self):
        self.tmp.cleanup()

    def test_sdl_carries_the_tag_in_the_placement_name(self):
        agent = Path(self.tmp.name) / "agent.py"
        agent.write_text("AGENT\n")
        old = akash_mod.AGENT
        akash_mod.AGENT = agent
        try:
            backend = AkashBackend(self.cfg, api_key="x")
            sdl = backend.sdl(BoxSpec(gpus=0, run_id=f"{INSTALL}:{RUN}"), "tok")
        finally:
            akash_mod.AGENT = old
        self.assertIn(f"dcloud-{INSTALL}-{RUN}:", sdl)
        self.assertEqual(sdl.count(f"dcloud-{INSTALL}-{RUN}"), 2)

    def test_closed_starting_box_reports_closed(self):
        State(self.cfg).save(
            "dead",
            {
                "name": "dead",
                "dseq": "42",
                "run_id": f"{INSTALL}:{RUN}",
                "created": time.time() - 10,
                "closed": time.time(),
                "url": "",
                "phase": "creating",
                "note": "start failed: BootFailed",
                "spec": {},
            },
        )
        box = Box.attach("dead", cfg=self.cfg)
        status = box.status()
        self.assertEqual(status.state, "closed")
        self.assertIn("BootFailed", status.extra["note"])

    def test_get_names_the_missing_file(self):
        class Missing:
            def stat(self, remote):
                raise BoxError(404, '{"error": "missing"}')

        box = Box(name="x", cfg=self.cfg, backend=SimBackend(), gpus=0, hours=1)
        box.handle = Handle(
            name="x",
            backend="sim",
            dseq="d1",
            provider="p",
            url="http://sim",
            token="t",
            usd_hr=0.0,
            created=0.0,
            hours=1.0,
            gpu="",
        )
        box.client = Missing()
        box._opened = True
        with self.assertRaises(BargeError) as caught:
            box.get("out/nope.json")
        self.assertIn("out/nope.json is not on x", str(caught.exception))
        self.assertIn("barge files x", str(caught.exception))

    def test_wait_says_which_job_failed_and_with_what(self):
        box = Box(name="x", cfg=self.cfg, backend=SimBackend(), gpus=0, hours=1)
        job = Job(box, "train")
        err = io.StringIO()
        with (
            mock.patch.object(box, "check_boot"),
            mock.patch.object(
                box, "job", return_value={"exit": 3, "running": False, "log": "boom"}
            ),
            redirect_stderr(err),
        ):
            rc = job.wait(every=0)
        self.assertEqual(rc, 3)
        self.assertIn("job train failed with exit 3", err.getvalue())

    def test_unknown_tag_is_reported_not_closed(self):
        backend = AkashBackend(self.cfg, api_key="x")
        handle = Handle(
            name="",
            backend="akash",
            dseq="42",
            provider="p",
            url="",
            token="",
            usd_hr=0.0,
            created=0.0,
            hours=0.0,
            gpu="",
        )
        closed = []
        backend.list_active = lambda: [handle]
        backend.tag = lambda dseq: UNKNOWN_TAG
        backend._close_verified = lambda dseq: closed.append(dseq)
        result = backend.reconcile(INSTALL, set(), set())
        self.assertEqual(result["unknown"], ["42"])
        self.assertEqual(result["closed"], [])
        self.assertEqual(closed, [])

    def test_boot_verdict_names_a_setup_command(self):
        text = boot_verdict(0.0, 200.0, 180.0)
        self.assertIn("--setup", text)
        self.assertIn("apt-get", text)
        self.assertIn("apk add", text)
        self.assertIn("covers --setup", text)

    def test_clock_uses_minutes_and_seconds(self):
        self.assertEqual(_clock(3), "00:03")
        self.assertEqual(_clock(63), "01:03")
        self.assertEqual(_clock(3603), "60:03")


if __name__ == "__main__":
    unittest.main()
