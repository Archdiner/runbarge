import os
import secrets
import unittest

from base import SRC  # noqa: F401

from barge.backends.akash import AkashBackend
from barge.config import load_config
from barge.core.job import Box


@unittest.skipUnless(os.environ.get("BARGE_LIVE") == "1", "set BARGE_LIVE=1 to rent a real box")
class LiveContractTest(unittest.TestCase):
    def test_the_command_reaches_the_container(self):
        name = "live-" + secrets.token_hex(4)
        with Box(
            name=name,
            gpus=0,
            image="python:3.12-slim",
            hours=1,
            max_usd_hr=0.05,
            persist="1Gi",
        ) as box:
            job = box.run(
                "probe",
                "cat /w/created_by_barge 2>/dev/null || "
                "echo reached > /w/created_by_barge; "
                "cat /w/created_by_barge",
            )
            self.assertEqual(job.wait(every=2), 0)
            self.assertIn("reached", job.logs())
            cfg = load_config()
            tag = AkashBackend(cfg).tag(box.handle.dseq)
            self.assertTrue(
                tag.startswith(f"{cfg.installation_id}:"),
                f"the Console did not return a readable tag: {tag!r}",
            )


if __name__ == "__main__":
    unittest.main()
