import os
import random
import tempfile
import unittest
from pathlib import Path

from base import SRC, AgentProcess  # noqa: F401

from barge.backends.akash import AkashBackend
from barge.backends.base import BoxSpec, Offer
from barge.config import load_config
from barge.core.decisions import (
    JobOutcome,
    OutcomeKind,
    budget_allows,
    choose_offer,
    job_outcome,
)
from barge.core.job import Box
from barge.core.state import State
from barge.errors import BargeError, BoxError, CloseFailed, Crash
from barge.sim.account import SimBackend


def cfg_at(root: str):
    cfg = load_config()
    cfg.state_dir = Path(root)
    cfg.orphan_grace_s = 0
    cfg.ensure()
    return cfg


class GuaranteeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = cfg_at(os.path.join(self.tmp.name, "state"))

    def tearDown(self):
        self.tmp.cleanup()

    def active_owned(self, sim: SimBackend) -> list[str]:
        return [
            d.dseq
            for d in sim.deployments.values()
            if d.state == "active" and d.run_id.startswith(f"{self.cfg.installation_id}:")
        ]

    def test_starting_box_is_tracked_before_ready(self):
        sim = SimBackend(crash_after_create=1)
        with self.assertRaises(Crash):
            Box(name="a", backend=sim, cfg=self.cfg, gpus=0, hours=1).open()
        data = State(self.cfg).load("a")
        self.assertEqual(data["dseq"], "d1")
        self.assertEqual(data["url"], "")
        self.assertTrue(data.get("run_id"))
        with self.assertRaises(BargeError):
            Box.attach("a", cfg=self.cfg, backend=sim)

    def test_g1_crash_after_create_leaves_no_orphan(self):
        sim = SimBackend(crash_after_create=1)
        box = Box(name="a", backend=sim, cfg=self.cfg, gpus=0, hours=1)
        with self.assertRaises(Crash):
            box.open()
        self.assertEqual(len(self.active_owned(sim)), 1)
        Box(name="b", backend=sim, cfg=self.cfg, gpus=0, hours=1).reconcile()
        self.assertEqual(self.active_owned(sim), [])
        self.assertTrue(State(self.cfg).load("a").get("closed"))

    def test_g1_grace_holds_before_closing(self):
        self.cfg.orphan_grace_s = 600
        sim = SimBackend(crash_after_create=1)
        with self.assertRaises(Crash):
            Box(name="a", backend=sim, cfg=self.cfg, gpus=0, hours=1).open()
        Box(name="b", backend=sim, cfg=self.cfg, gpus=0, hours=1).reconcile()
        self.assertEqual(len(self.active_owned(sim)), 1)
        state = State(self.cfg)
        intent = state.intents()[0]
        state.update_intent(intent["run_id"], created=0)
        Box(name="c", backend=sim, cfg=self.cfg, gpus=0, hours=1).reconcile()
        self.assertEqual(self.active_owned(sim), [])

    def test_g1_dry_run_does_not_close_orphan(self):
        sim = SimBackend(crash_after_create=1)
        with self.assertRaises(Crash):
            Box(name="a", backend=sim, cfg=self.cfg, gpus=0, hours=1).open()
        result = Box(name="b", backend=sim, cfg=self.cfg, gpus=0, hours=1).reconcile(apply=False)
        self.assertTrue(result["orphans"])
        self.assertEqual(result["closed"], [])
        self.assertEqual(len(self.active_owned(sim)), 1)
        Box(name="c", backend=sim, cfg=self.cfg, gpus=0, hours=1).reconcile()
        self.assertEqual(self.active_owned(sim), [])

    def test_g1_live_lock_blocks_cleanup(self):
        sim = SimBackend(crash_after_create=1)
        with self.assertRaises(Crash):
            Box(name="a", backend=sim, cfg=self.cfg, gpus=0, hours=1).open()
        state = State(self.cfg)
        run_id = state.intents()[0]["run_id"]
        fd = state.acquire_lock(run_id)
        try:
            Box(name="b", backend=sim, cfg=self.cfg, gpus=0, hours=1).reconcile()
            self.assertEqual(len(self.active_owned(sim)), 1)
        finally:
            state.release_lock(fd)
        Box(name="c", backend=sim, cfg=self.cfg, gpus=0, hours=1).reconcile()
        self.assertEqual(self.active_owned(sim), [])

    def test_g1_close_failure_does_not_claim_closed(self):
        sim = SimBackend(fail_close=1)
        box = Box(name="a", backend=sim, cfg=self.cfg, gpus=0, hours=1)
        box.open()
        with self.assertRaises(CloseFailed):
            box.close()
        self.assertIsNone(State(self.cfg).load("a").get("closed"))
        box.close()
        self.assertEqual(self.active_owned(sim), [])

    def test_g2_foreign_deployment_is_untouched(self):
        sim = SimBackend(foreign=1)
        box = Box(name="a", backend=sim, cfg=self.cfg, gpus=0, hours=1)
        box.open()
        result = box.reconcile()
        active_foreign = [
            d
            for d in sim.deployments.values()
            if not d.run_id.startswith(f"{self.cfg.installation_id}:") and d.state == "active"
        ]
        self.assertEqual(len(active_foreign), 1)
        self.assertTrue(result["foreign"])
        box.close()

    def test_g3_offer_choice_never_denied_or_over_cap(self):
        offers = [
            Offer("cheap-denied", "a100", 0.1),
            Offer("too-much", "a100", 2.0),
            Offer("good", "a100", 0.5),
            Offer("better", "a100", 0.3),
        ]
        chosen = choose_offer(offers, 1.0, {"cheap-denied"})
        self.assertEqual(chosen.provider, "better")
        self.assertIsNone(choose_offer(offers, 0.05, set()))
        self.assertEqual(
            choose_offer(offers, 1.0, {"cheap-denied"}, prefer="good").provider,
            "good",
        )
        self.assertFalse(budget_allows(1.0, 1.0, 1.0, 2.0))
        self.assertTrue(budget_allows(0.0, 0.0, 1.0, 2.0))
        self.assertTrue(budget_allows(0.5, 0.5, 1.0, 2.0))
        self.assertEqual(choose_offer([Offer("x", "a100", 1.0)], 1.0, set()).provider, "x")
        self.assertEqual(
            choose_offer([Offer("x", "a100", 1.0 + 1e-9)], 1.0, set()).provider,
            "x",
        )
        self.assertIsNone(choose_offer([Offer("x", "a100", 1.0)], 0.99, set()))
        self.assertEqual(
            choose_offer(offers, 1.0, {"cheap-denied"}, prefer="missing").provider,
            "better",
        )

    def test_g4_success_only_on_exit_zero(self):
        self.assertTrue(job_outcome({"exit": 0, "running": False}).succeeded)
        self.assertEqual(job_outcome({"exit": 7, "running": False}).code, 7)
        self.assertEqual(job_outcome({"unknown": True}).kind, OutcomeKind.LOST)
        self.assertIn("restart", job_outcome({"unknown": True}).reason)
        self.assertEqual(job_outcome({"lost": True}).code, 3)
        self.assertEqual(job_outcome({"exit": None, "running": False}).kind, OutcomeKind.LOST)
        self.assertIn("never", job_outcome({"exit": None, "running": False}).reason)
        self.assertFalse(job_outcome({"exit": 1, "running": False}).succeeded)
        self.assertEqual(job_outcome({"running": True}).kind, OutcomeKind.RUNNING)
        self.assertEqual(job_outcome({"exit": -15, "running": False}).code, -15)
        self.assertEqual(job_outcome({"unknown": True}).code, 3)
        self.assertEqual(
            job_outcome({"unknown": False, "lost": False, "running": True}).kind,
            OutcomeKind.RUNNING,
        )
        self.assertEqual(job_outcome({"unknown": True, "exit": 0}).kind, OutcomeKind.LOST)
        self.assertEqual(job_outcome({"lost": True, "exit": 0}).kind, OutcomeKind.LOST)
        self.assertEqual(job_outcome({"exit": 1}).code, 1)
        self.assertEqual(job_outcome({"exit": -1}).code, -1)
        self.assertEqual(job_outcome({"exit": 0, "running": True}).kind, OutcomeKind.RUNNING)

    def test_outcome_codes(self):
        expected = {
            OutcomeKind.SUCCEEDED: 0,
            OutcomeKind.LOST: 3,
            OutcomeKind.UNREACHABLE: 4,
            OutcomeKind.START_TIMEOUT: 4,
            OutcomeKind.NO_BID: 4,
            OutcomeKind.OVER_BUDGET: 4,
            OutcomeKind.CLOSE_FAILED: 5,
            OutcomeKind.RUNNING: 1,
        }
        for kind, code in expected.items():
            self.assertEqual(JobOutcome(kind).code, code)
        self.assertEqual(JobOutcome(OutcomeKind.FAILED, exit_code=9).code, 9)
        self.assertEqual(JobOutcome(OutcomeKind.FAILED, exit_code=None).code, 1)
        self.assertFalse(JobOutcome(OutcomeKind.FAILED).succeeded)
        self.assertTrue(JobOutcome(OutcomeKind.SUCCEEDED).succeeded)

    def test_g7_open_is_idempotent(self):
        sim = SimBackend()
        first = Box(name="same", backend=sim, cfg=self.cfg, gpus=0, hours=1).open()
        second = Box(name="same", backend=sim, cfg=self.cfg, gpus=0, hours=1).open()
        self.assertEqual(first.handle.dseq, second.handle.dseq)
        self.assertEqual(len([d for d in sim.deployments.values() if d.run_id]), 1)
        first.close()
        second.close()

    def test_g5_download_is_exact_or_absent(self):
        tmp = tempfile.TemporaryDirectory()
        agent = AgentProcess(tmp.name)
        agent.start()
        agent.wait_ready()
        client = agent.client()
        local = os.path.join(tmp.name, "src")
        with open(local, "wb") as fh:
            fh.write(os.urandom(250_000))
        client.put(local, "x")
        dest = os.path.join(tmp.name, "out")
        client.sha = lambda _: "deadbeef"
        with self.assertRaises(BoxError):
            client.get("x", dest)
        self.assertFalse(os.path.exists(dest))
        self.assertFalse(os.path.exists(dest + ".barge-part"))
        agent.stop()
        tmp.cleanup()

    def test_g5_bad_commit_leaves_no_final_file(self):
        tmp = tempfile.TemporaryDirectory()
        agent = AgentProcess(tmp.name)
        agent.start()
        agent.wait_ready()
        client = agent.client()
        data = os.urandom(1000)
        client.req("PUT", "/f/x?offset=0&total=1000", data=data)
        with self.assertRaises(BoxError):
            client.req("POST", "/commit", json={"path": "x", "sha": "bad"})
        self.assertFalse(os.path.exists(os.path.join(tmp.name, "x")))
        client.req("PUT", "/f/x?offset=0&total=1000", data=data)
        client.req(
            "POST",
            "/commit",
            json={"path": "x", "sha": __import__("hashlib").sha256(data).hexdigest()},
        )
        self.assertTrue(os.path.exists(os.path.join(tmp.name, "x")))
        agent.stop()
        tmp.cleanup()

    def test_g5_chunks_reordered_duplicated_and_retried(self):
        import hashlib

        tmp = tempfile.TemporaryDirectory()
        agent = AgentProcess(tmp.name)
        agent.start()
        agent.wait_ready()
        client = agent.client()
        data = os.urandom(3_500_000)
        chunk = 1_000_000
        digest = hashlib.sha256(data).hexdigest()
        for index in (2, 0, 1, 3, 0):
            body = data[index * chunk : (index + 1) * chunk]
            client.req(
                "PUT",
                f"/f/x?offset={index * chunk}&total={len(data)}",
                data=body,
            )
        client.req("POST", "/commit", json={"path": "x", "sha": digest})
        local = os.path.join(tmp.name, "back")
        client.get("x", local)
        with open(local, "rb") as fh:
            self.assertEqual(fh.read(), data)
        agent.stop()
        tmp.cleanup()

    def test_g5_dropped_chunk_never_commits(self):
        import hashlib

        tmp = tempfile.TemporaryDirectory()
        agent = AgentProcess(tmp.name)
        agent.start()
        agent.wait_ready()
        client = agent.client()
        data = os.urandom(2_000_000)
        client.req("PUT", "/f/x?offset=0&total=2000000", data=data[:1_000_000])
        with self.assertRaises(BoxError):
            client.req(
                "POST",
                "/commit",
                json={"path": "x", "sha": hashlib.sha256(data).hexdigest()},
            )
        self.assertFalse(os.path.exists(os.path.join(tmp.name, "x")))
        agent.stop()
        tmp.cleanup()


class SimulationTest(unittest.TestCase):
    def test_two_hundred_seeds_hold_g1_g2_g7(self):
        for seed in range(200):
            rng = random.Random(seed)
            with tempfile.TemporaryDirectory() as root:
                cfg = cfg_at(os.path.join(root, "state"))
                sim = SimBackend(
                    crash_after_create=1 if rng.random() < 0.4 else 0,
                    fail_close=1 if rng.random() < 0.2 else 0,
                    foreign=1 if rng.random() < 0.2 else 0,
                )
                box = Box(name=f"b{seed}", backend=sim, cfg=cfg, gpus=0, hours=1)
                crashed = False
                try:
                    box.open()
                except Crash:
                    crashed = True
                if crashed:
                    Box(name=f"r{seed}", backend=sim, cfg=cfg, gpus=0, hours=1).reconcile()
                else:
                    try:
                        box.close()
                    except CloseFailed:
                        Box(name=f"r{seed}", backend=sim, cfg=cfg, gpus=0, hours=1).reconcile()
                        box.close()
                open_owned = {
                    d["run_id"]
                    for d in Box(name=f"z{seed}", backend=sim, cfg=cfg, gpus=0, hours=1).state.all()
                    if not d.get("closed") and d.get("run_id")
                }
                for dep in sim.deployments.values():
                    if dep.state == "active" and dep.run_id.startswith(f"{cfg.installation_id}:"):
                        self.assertIn(dep.run_id, open_owned)
                for dep in sim.deployments.values():
                    if not dep.run_id.startswith(f"{cfg.installation_id}:"):
                        self.assertEqual(dep.state, "active")


class QuoteIntentTest(unittest.TestCase):
    def test_quote_records_and_closes_an_intent(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = cfg_at(os.path.join(tmp, "state"))
            backend = AkashBackend(cfg, api_key="test")
            seen = []

            def fake(method, path, **kw):
                seen.append((method, path))
                if method == "POST":
                    return {"data": {"dseq": "4242"}}
                if path.startswith("/bids"):
                    return {"data": []}
                if method == "DELETE":
                    return {"data": {}}
                return {"data": {"deployment": {"state": "closed"}}}

            backend.api = fake  # type: ignore[method-assign]
            offers = backend.quote(BoxSpec(gpus=0, hours=1, max_usd_hr=1.0))
            self.assertEqual(offers, [])
            state = State(cfg)
            intents = state.intents()
            self.assertEqual(len(intents), 1)
            self.assertTrue(intents[0]["closed"])
            self.assertEqual(intents[0]["dseq"], "4242")
            self.assertIn(("DELETE", "/deployments/4242"), seen)


if __name__ == "__main__":
    unittest.main()
