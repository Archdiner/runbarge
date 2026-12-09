from __future__ import annotations

import os
import secrets
import tempfile
import unittest
from pathlib import Path

from barge.kernel.ids import box_name
from barge.kernel.outcome import Kind
from barge.kernel.spec import BoxSpec
from barge.surfaces.bootstrap import make_env
from barge.workflows.read import boxes as read_boxes
from barge.workflows.write import fleet


@unittest.skipUnless(os.environ.get("BARGE_LIVE") == "1", "opt-in live contract test")
class LiveContractTest(unittest.TestCase):
    def test_live_cpu_roundtrip_leaves_zero_ours(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_vars = {**os.environ, "BARGE_STATE_DIR": tmp}
            env, _ = make_env(lambda _: None, env_vars=env_vars)
            spec = BoxSpec(
                gpus=0,
                cpu=1,
                mem="1Gi",
                disk="2Gi",
                image="python:3.12-slim",
                hours=1,
                max_usd_hr=0.05,
                retries=1,
            )
            out = Path(tmp) / "out.txt"
            name = box_name("live-" + secrets.token_hex(3))
            res = fleet.run(
                env,
                name,
                spec,
                [],
                "echo ok > out.txt",
                [f"out.txt:{out}"],
                False,
                2.0,
                10.0,
                env.budget(1200),
            )
            self.assertEqual(Kind.OK, res.kind)
            self.assertEqual("ok\n", out.read_text())
            listed = read_boxes.ls(env, env.budget(60))
            self.assertEqual(0, listed.data["ours_open"])


if __name__ == "__main__":
    unittest.main()
