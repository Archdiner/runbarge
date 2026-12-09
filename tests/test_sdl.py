import tempfile
import unittest
from pathlib import Path

from base import SRC  # noqa: F401

from barge.backends import akash as akash_mod
from barge.backends.akash import AkashBackend
from barge.backends.base import BoxSpec
from barge.config import Config


class SDLTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.agent = Path(self.tmp.name) / "agent.py"
        self.agent.write_text("AGENT\n")
        self.old = akash_mod.AGENT
        akash_mod.AGENT = self.agent
        self.backend = AkashBackend(Config(api_key="x"), api_key="x")

    def tearDown(self):
        akash_mod.AGENT = self.old
        self.tmp.cleanup()

    def test_cpu_snapshot(self):
        spec = BoxSpec(
            gpus=0, cpu=1, mem="1Gi", disk="2Gi", persist="1Gi", hours=1, max_usd_hr=0.05
        )
        sdl = self.backend.sdl(spec, "tok")
        with open("tests/golden/sdl_cpu.yaml") as fh:
            self.assertEqual(fh.read(), sdl)

    def test_gpu_snapshot(self):
        spec = BoxSpec(
            gpu_models=["a100", "h100"],
            gpus=1,
            cpu=8,
            mem="64Gi",
            disk="50Gi",
            persist="400Gi",
            max_usd_hr=1.0,
        )
        sdl = self.backend.sdl(spec, "tok")
        with open("tests/golden/sdl_gpu.yaml") as fh:
            self.assertEqual(fh.read(), sdl)

    def test_boot_args_survive_kubernetes_expansion(self):
        sdl = self.backend.sdl(BoxSpec(gpus=0, setup="pip install x"), "tok")
        self.assertNotIn("$(", sdl, "kubernetes rewrites $(NAME) in container args")
        self.assertIn('"BOX_SETUP=pip install x"', sdl)
        self.assertNotIn("exec python /w", sdl)

    def test_no_gpu_block_for_cpu(self):
        sdl = self.backend.sdl(BoxSpec(gpus=0), "tok")
        self.assertNotIn("gpu:", sdl)

    def test_unpinned_gpu_uses_the_default_model_list(self):
        sdl = self.backend.sdl(BoxSpec(gpu_models=["any"]), "tok")
        self.assertIn("gpu:\n          units: 1", sdl)
        self.assertIn("- model: a100", sdl)
        self.assertNotIn("nvidia: []", sdl)

    def test_any_resolves_to_live_nvidia_models(self):
        def fake(method, path, **kw):
            self.assertEqual(path, "/gpu")
            return {
                "gpus": {
                    "details": {
                        "nvidia": [{"model": "a100"}, {"model": "a100"}, {"model": "h100"}],
                        "amd": [{"model": "mi300x"}],
                    }
                }
            }

        self.backend.api = fake  # type: ignore[method-assign]
        spec = self.backend._with_models(BoxSpec(gpu_models=["any"]))
        self.assertEqual(spec.gpu_models, ["a100", "h100"])
        pinned = BoxSpec(gpu_models=["a100"])
        self.assertIs(self.backend._with_models(pinned), pinned)

    def test_price_ceiling_from_max_usd_hr(self):
        sdl = self.backend.sdl(BoxSpec(max_usd_hr=1.0), "tok")
        self.assertIn("amount: 2083", sdl)


if __name__ == "__main__":
    unittest.main()
