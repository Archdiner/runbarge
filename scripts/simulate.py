import argparse
import random
import tempfile
from pathlib import Path

from barge.config import load_config
from barge.core.job import Box
from barge.core.state import State
from barge.errors import CloseFailed, Crash
from barge.sim.account import SimBackend


def one(seed: int) -> None:
    rng = random.Random(seed)
    with tempfile.TemporaryDirectory() as root:
        cfg = load_config()
        cfg.state_dir = Path(root) / "state"
        cfg.ensure()
        sim = SimBackend(
            crash_after_create=1 if rng.random() < 0.4 else 0,
            fail_close=1 if rng.random() < 0.2 else 0,
            foreign=1 if rng.random() < 0.2 else 0,
        )
        box = Box(name=f"b{seed}", backend=sim, cfg=cfg, gpus=0, hours=1)
        try:
            box.open()
        except Crash:
            state = State(cfg)
            for intent in state.intents():
                if not intent.get("closed"):
                    state.update_intent(intent["run_id"], deadline=0)
            Box(name=f"r{seed}", backend=sim, cfg=cfg, gpus=0, hours=1).reconcile()
        else:
            try:
                box.close()
            except CloseFailed:
                Box(name=f"r{seed}", backend=sim, cfg=cfg, gpus=0, hours=1).reconcile()
                box.close()

        open_owned = {
            str(data.get("run_id"))
            for data in State(cfg).all()
            if not data.get("closed") and data.get("run_id")
        }
        for dep in sim.deployments.values():
            if dep.state == "active" and dep.run_id.startswith(f"{cfg.installation_id}:"):
                assert dep.run_id in open_owned, (seed, dep)
            if not dep.run_id.startswith(f"{cfg.installation_id}:"):
                assert dep.state == "active", (seed, dep)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--seeds", type=int, default=100_000)
    args = parser.parse_args()
    for seed in range(args.seeds):
        one(seed)
        if seed and seed % 1000 == 0:
            print(seed, flush=True)
    print(f"{args.seeds} seeds ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
