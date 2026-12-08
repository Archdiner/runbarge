import os
import tempfile
import unittest

from base import SRC  # noqa: F401

from skygpu.backends.fake import FakeBackend
from skygpu.config import load_config
from skygpu.core import ledger as ledger_mod
from skygpu.core.job import Box


class BoxTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = load_config()
        self.cfg.state_dir = __import__("pathlib").Path(self.tmp.name) / "state"
        self.cfg.ensure()
        self.box_root = os.path.join(self.tmp.name, "w")
        os.makedirs(self.box_root, exist_ok=True)
        self.backend = FakeBackend(root=self.box_root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_context_run_wait_get_and_ledger(self):
        local_in = os.path.join(self.tmp.name, "in.txt")
        local_out = os.path.join(self.tmp.name, "out.txt")
        with open(local_in, "w") as fh:
            fh.write("hello\n")
        box = Box(name="t", backend=self.backend, cfg=self.cfg, gpus=0, hours=1)
        with box:
            box.put(local_in, "in.txt")
            job = box.run("j", "cat in.txt > out.txt")
            rc = job.wait(get=[f"out.txt:{local_out}"], down=True, every=0.2)
        self.assertEqual(rc, 0)
        with open(local_out) as fh:
            self.assertEqual(fh.read(), "hello\n")
        rows = ledger_mod.read(self.cfg.ledger_path)
        self.assertEqual(len(rows), 1)
        self.assertFalse(rows[0]["start_failed"])
        self.assertEqual(rows[0]["exit"], 0)
        self.assertEqual(rows[0]["backend"], "fake")

    def test_job_exit_code_is_reported(self):
        box = Box(name="t2", backend=self.backend, cfg=self.cfg, gpus=0, hours=1)
        with box:
            job = box.run("j", "exit 9")
            self.assertEqual(job.wait(every=0.2), 9)

    def test_unknown_job_is_lost(self):
        box = Box(name="t3", backend=self.backend, cfg=self.cfg, gpus=0, hours=1)
        with box:
            job = box.run("real", "true")
            job.wait(every=0.2)
            from skygpu.core.job import Job

            self.assertEqual(Job(box, "nope").wait(every=0.2), 3)

    def test_directory_get(self):
        out_dir = os.path.join(self.tmp.name, "outdir")
        box = Box(name="t4", backend=self.backend, cfg=self.cfg, gpus=0, hours=1)
        with box:
            job = box.run("j", "mkdir -p out && echo a > out/a.txt && echo b > out/b.txt")
            rc = job.wait(get=[f"out:{out_dir}"], every=0.2)
        self.assertEqual(rc, 0)
        self.assertEqual(sorted(os.listdir(out_dir)), ["a.txt", "b.txt"])
        with open(os.path.join(out_dir, "a.txt")) as fh:
            self.assertEqual(fh.read(), "a\n")

    def test_up_is_idempotent_for_an_open_name(self):
        first = Box(name="same", backend=self.backend, cfg=self.cfg, gpus=0, hours=1).open()
        second = Box(name="same", backend=self.backend, cfg=self.cfg, gpus=0, hours=1).open()
        self.assertEqual(first.handle.dseq, second.handle.dseq)
        first.close()
        second.close()


if __name__ == "__main__":
    unittest.main()
