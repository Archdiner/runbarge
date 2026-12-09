import itertools
import unittest
from pathlib import Path

from barge.kernel.accounting import (
    AttemptCost,
    BlockTime,
    Rates,
    RunCost,
    runtime_hours_for_attempt,
    runtime_limit_hours,
    worst_case_spend,
)
from barge.kernel.ids import install_id, run_id, run_token
from barge.kernel.outcome import EXIT_CODES, InvalidInput, Kind
from barge.kernel.sdl import render
from barge.kernel.spec import DEFAULT_GPU_MODELS, BoxSpec
from barge.kernel.state import BoxEvent, BoxPhase, BoxState, transition
from barge.kernel.tags import Owner, placement_name, read_tag
from barge.surfaces.handlers import job_command
from barge.workflows.views import clock

GOLDEN = Path(__file__).parent / "golden"
RATES = Rates(BlockTime(6.0, "configured", 0), 1.0)
INSTALL = install_id("3bcd11dfe76a0af2")
RUN = run_id(INSTALL, run_token("cfa72bf273e286b7"))
CPU = BoxSpec(gpus=0, cpu=1, mem="1Gi", disk="2Gi", persist="1Gi", hours=1, max_usd_hr=0.05)
GPU = BoxSpec(
    gpu_models=("a100", "h100"),
    gpus=1,
    cpu=8,
    mem="64Gi",
    disk="50Gi",
    persist="400Gi",
    max_usd_hr=1.0,
)


def sdl(spec: BoxSpec, run=None) -> str:
    return render(
        spec,
        token="tok",
        run=run,
        uact_ceiling=RATES.uact_ceiling(spec.max_usd_hr),
        agent_source=b"AGENT\n",
    )


class SDLTest(unittest.TestCase):
    def test_cpu_snapshot(self):
        self.assertEqual((GOLDEN / "sdl_cpu.yaml").read_text(), sdl(CPU))

    def test_gpu_snapshot(self):
        self.assertEqual((GOLDEN / "sdl_gpu.yaml").read_text(), sdl(GPU))

    def test_price_ceiling_follows_the_measured_block_time(self):
        self.assertIn("amount: 1666", sdl(GPU))
        slow = Rates(BlockTime(7.5, "measured", 30), 1.0)
        self.assertEqual(2083, slow.uact_ceiling(1.0))
        self.assertLessEqual(RATES.usd_hr(RATES.uact_ceiling(1.0)), 1.0)

    def test_no_gpu_block_for_cpu(self):
        self.assertNotIn("gpu:", sdl(CPU))

    def test_every_gpu_sdl_has_a_vendor_and_a_model(self):
        for models in ((), DEFAULT_GPU_MODELS, ("a100",)):
            text = sdl(BoxSpec(gpu_models=models or DEFAULT_GPU_MODELS))
            self.assertIn("nvidia:", text, models)
            self.assertIn("- model:", text, models)
            self.assertNotIn("nvidia: []", text, models)

    def test_setup_survives_kubernetes_expansion(self):
        text = sdl(BoxSpec(gpus=0, setup="pip install x"))
        self.assertNotIn("$(", text)
        self.assertIn('"BOX_SETUP=pip install x"', text)

    def test_sdl_carries_the_tag_in_the_placement_name(self):
        text = sdl(CPU, RUN)
        self.assertIn(f"dcloud-{INSTALL}-cfa72bf273e286b7:", text)
        self.assertEqual(f"dcloud-{INSTALL}-cfa72bf273e286b7", placement_name(RUN))
        self.assertEqual("dcloud", placement_name(None))


class TagTest(unittest.TestCase):
    def test_visible_env_wins(self):
        tag = read_tag(f"env:\n  - BARGE_RUN_ID={RUN}\n", INSTALL)
        self.assertEqual((Owner.THIS_INSTALL, RUN), (tag.owner, tag.run))

    def test_redacted_env_falls_back_to_the_placement(self):
        text = sdl(CPU, RUN).replace(f"BARGE_RUN_ID={RUN}", "BARGE_RUN_ID=ac-secret://abc")
        tag = read_tag(text, INSTALL)
        self.assertEqual((Owner.THIS_INSTALL, RUN), (tag.owner, tag.run))

    def test_other_install_is_labelled_as_such(self):
        self.assertEqual(Owner.OTHER_INSTALL, read_tag(sdl(CPU, RUN), install_id("0" * 16)).owner)

    def test_redacted_without_a_placement_is_unknown(self):
        text = "env:\n  - BARGE_RUN_ID=ac-secret://abc\nprofiles:\n  placement:\n    dcloud:\n"
        self.assertEqual(Owner.BARGE_UNKNOWN, read_tag(text, INSTALL).owner)

    def test_no_tag_at_all_is_not_barge(self):
        self.assertEqual(Owner.NOT_BARGE, read_tag("env: []\n", INSTALL).owner)


class ReducerTest(unittest.TestCase):
    def test_closed_is_terminal_for_every_event(self):
        for phase in (BoxPhase.CLOSED, BoxPhase.ABANDONED):
            for event in BoxEvent:
                nxt, effects = transition(BoxState(phase), event)
                self.assertEqual(phase, nxt.phase, (phase, event))
                self.assertEqual((), tuple(effects))

    def test_a_404_is_never_closed(self):
        for phase, event in itertools.product(
            BoxPhase, (BoxEvent.PROVIDER_404, BoxEvent.CHAIN_MISSING)
        ):
            nxt, _ = transition(BoxState(phase), event)
            if phase is not BoxPhase.CLOSED:
                self.assertIsNot(BoxPhase.CLOSED, nxt.phase, (phase, event))

    def test_only_chain_closed_reaches_closed(self):
        for phase, event in itertools.product(BoxPhase, BoxEvent):
            nxt, _ = transition(BoxState(phase), event)
            if nxt.phase is BoxPhase.CLOSED and phase is not BoxPhase.CLOSED:
                self.assertIs(BoxEvent.CHAIN_CLOSED, event, phase)

    def test_close_timeout_stays_unconfirmed_even_when_cancelled(self):
        s, _ = transition(BoxState(BoxPhase.READY), BoxEvent.CANCEL)
        self.assertEqual(BoxPhase.CLOSING, s.phase)
        self.assertTrue(s.cancel)
        timed_out, _ = transition(s, BoxEvent.CLOSE_TIMEOUT)
        self.assertEqual(BoxPhase.CLOSE_UNCONFIRMED, timed_out.phase)
        retried, _ = transition(timed_out, BoxEvent.CANCEL)
        self.assertEqual(BoxPhase.CLOSING, retried.phase)


class AccountingTest(unittest.TestCase):
    def attempt(self, phase, closed_at=None):
        return AttemptCost(1, phase, RATES.uact_ceiling(1.0), 0.0, closed_at, 7200.0)

    def test_unconfirmed_close_is_billed_to_the_runtime_limit(self):
        run = RunCost((self.attempt(BoxPhase.CLOSE_UNCONFIRMED),), None, 1.0)
        self.assertAlmostEqual(worst_case_spend(run, RATES, 60.0), RATES.usd_hr(1666) * 2, places=6)

    def test_confirmed_close_stops_the_meter(self):
        run = RunCost((self.attempt(BoxPhase.CLOSED, 3600.0),), None, 1.0)
        self.assertAlmostEqual(worst_case_spend(run, RATES, 99999.0), RATES.usd_hr(1666), places=6)

    def test_next_attempt_runtime_fits_the_remaining_budget(self):
        run = RunCost((self.attempt(BoxPhase.CLOSED, 3600.0),), 1.5, 1.0)
        hours = runtime_hours_for_attempt(run, RATES, 4000.0, 3.0)
        self.assertLessEqual(worst_case_spend(run, RATES, 4000.0) + hours * 1.0, 1.5 + 1e-9)

    def test_runtime_limit_hours_is_an_integer(self):
        self.assertEqual(runtime_limit_hours(1.0), 1)
        self.assertEqual(runtime_limit_hours(0.2), 1)
        self.assertEqual(runtime_limit_hours(2.4), 3)
        self.assertIsInstance(runtime_limit_hours(1.0), int)


class SurfaceHelpersTest(unittest.TestCase):
    def test_one_argument_is_a_shell_line_and_several_are_argv(self):
        self.assertEqual("echo a && echo b", job_command(["--", "echo a && echo b"]))
        self.assertEqual("python -c 'print(1)'", job_command(["python", "-c", "print(1)"]))
        with self.assertRaises(InvalidInput):
            job_command(["--"])

    def test_clock_uses_minutes_and_seconds(self):
        self.assertEqual("01:05", clock(65))
        self.assertEqual("00:00", clock(-3))

    def test_every_outcome_has_a_distinct_exit_code(self):
        self.assertEqual(set(Kind), set(EXIT_CODES))
        self.assertEqual(len(EXIT_CODES), len(set(EXIT_CODES.values())))
        self.assertEqual(1, EXIT_CODES[Kind.JOB_FAILED])
