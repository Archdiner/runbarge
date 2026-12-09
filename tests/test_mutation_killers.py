from __future__ import annotations

import fcntl
import json
import math
import os
from pathlib import Path
from typing import Any, cast

import pytest

from barge.kernel.accounting import (
    AttemptCost,
    BlockTime,
    Rates,
    RunCost,
    attempt_billable_end,
    attempt_spend,
    budget_exhausted,
    remaining_budget,
    runtime_hours_for_attempt,
    runtime_limit_hours,
    worst_case_spend,
)
from barge.kernel.checkpoint import (
    CheckpointFile,
    CheckpointManifest,
    PresignedGrant,
    SyncPolicy,
    can_accept_manifest,
    checkpoint_prefix,
    select_latest_manifest,
    should_use_local_pull,
    validate_rel_path,
)
from barge.kernel.decisions import (
    Offer,
    ProviderHistory,
    budget_allows,
    choose_offer,
    provider_history,
    provider_score,
    rank_offers,
    why_chosen,
)
from barge.kernel.failover import (
    MIN_FAILOVER_RUNTIME_S,
    FailureClass,
    classify_failure,
    decide_failover,
    fenced_epoch_valid,
)
from barge.kernel.ids import box_name, dseq, install_id, run_id, run_token
from barge.kernel.inventory import (
    CHAIN_CLOSED,
    CHAIN_UNKNOWN,
    OWNER_LABELS,
    foreign_rows,
    local_rows,
)
from barge.kernel.outcome import CorruptState, InvalidInput, Kind
from barge.kernel.presets import (
    IMAGE_PRESETS,
    apply_preset,
    resolve_preset,
    status_risk_metrics,
)
from barge.kernel.records import (
    AttemptRecord,
    AttemptUpdate,
    CancelInfo,
    JobRecord,
    LedgerRow,
    Owner,
    RunRecord,
)
from barge.kernel.spec import DEFAULT_IMAGE, BoxSpec
from barge.kernel.state import (
    BoxEvent,
    BoxPhase,
    BoxState,
    Effect,
    JobEvent,
    JobPhase,
    job_event_from_report,
    job_transition,
    transition,
)
from barge.kernel.tags import Owner as TagOwner
from barge.kernel.tags import placement_name, read_tag
from barge.store.db import (
    DB_NAME,
    ID_FILE,
    NameTaken,
    ReadStore,
    ReentrantWrite,
    id_tag,
)
from barge.store.open import open_store, repair

INSTALL = install_id("0123456789abcdef")
RUN_A = run_id(INSTALL, run_token("1111111111111111"))
RUN_B = run_id(INSTALL, run_token("2222222222222222"))
SHA_A = "a" * 64
SHA_B = "b" * 64


def _make_run(
    *,
    run: Any = RUN_A,
    name: str = "box1",
    kind: str = "box",
    ended: float | None = None,
    attempts: tuple[AttemptRecord, ...] = (),
    hours: float = 1.0,
    budget_usd: float | None = None,
) -> RunRecord:
    return RunRecord(
        run=run,
        name=box_name(name),
        kind=kind,
        spec=BoxSpec(
            gpus=0,
            cpu=1,
            mem="1Gi",
            disk="2Gi",
            hours=hours,
            max_usd_hr=0.5,
            budget_usd=budget_usd,
        ),
        created=1000.0,
        deadline=4600.0,
        owner=Owner(42, "start", "host-a"),
        attempts=attempts,
        ended=ended,
    )


class TestCheckpointKillers:
    def test_validate_rel_path_rejects_all_invalid_forms(self) -> None:
        assert validate_rel_path("weights/model.pt") == "weights/model.pt"
        for bad in (
            "",
            cast(Any, None),
            cast(Any, 123),
            "/abs",
            "a\\b",
            "a\x00b",
            "a/../b",
            "a/./b",
            "a//b",
        ):
            with pytest.raises(InvalidInput):
                validate_rel_path(bad)

    def test_non_neg_int_and_finite_float_reject_bools_and_bad_values(self) -> None:
        assert CheckpointFile("a.bin", 0, SHA_A.upper()).sha256 == SHA_A
        for bad_size in (cast(Any, True), cast(Any, False), -1, cast(Any, 1.5), cast(Any, "0")):
            with pytest.raises(InvalidInput):
                CheckpointFile("a.bin", bad_size, SHA_A)
        for bad_sha in (cast(Any, 123), "z" * 64, "a" * 63):
            with pytest.raises(InvalidInput):
                CheckpointFile("a.bin", 1, bad_sha)
        for bad_ts in (
            cast(Any, True),
            cast(Any, False),
            cast(Any, "10.0"),
            math.nan,
            math.inf,
            -math.inf,
        ):
            with pytest.raises(InvalidInput):
                CheckpointManifest("run-1", 0, 0, bad_ts, ())
        valid = CheckpointManifest("run-1", 0, 0, 0, ())
        assert valid.created_at == 0.0
        assert isinstance(valid.created_at, float)

    def test_manifest_validation_duplicate_files_and_from_dict_guards(self) -> None:
        f1 = CheckpointFile("ckpt/step.bin", 10, SHA_A)
        f2 = CheckpointFile("ckpt/step.bin", 20, SHA_B)
        with pytest.raises(InvalidInput):
            CheckpointManifest("run-1", 0, 1, 100.0, (f1, f2))
        for bad_run_id in ("", "   ", cast(Any, 99)):
            with pytest.raises(InvalidInput):
                CheckpointManifest(bad_run_id, 0, 0, 1.0, ())

        with pytest.raises(InvalidInput):
            CheckpointManifest.from_dict(cast(Any, ["not-a-mapping"]))

        base: dict[str, Any] = {
            "run_id": "r1",
            "epoch": 0,
            "step": 1,
            "created_at": 10.0,
            "files": [{"rel_path": "a.pt", "size": 5, "sha256": SHA_A}],
        }
        for missing_key in ("run_id", "epoch", "step", "created_at", "files"):
            broken = dict(base)
            broken.pop(missing_key)
            with pytest.raises(InvalidInput):
                CheckpointManifest.from_dict(broken)

        for bad_files in ("abc", b"abc", 123):
            broken = dict(base, files=bad_files)
            with pytest.raises(InvalidInput):
                CheckpointManifest.from_dict(broken)

        with pytest.raises(InvalidInput):
            CheckpointManifest.from_dict(dict(base, files=["not-a-dict"]))

        for missing_item_key in ("rel_path", "size", "sha256"):
            item = {"rel_path": "a.pt", "size": 5, "sha256": SHA_A}
            item.pop(missing_item_key)
            with pytest.raises(InvalidInput):
                CheckpointManifest.from_dict(dict(base, files=[item]))

        with pytest.raises(InvalidInput):
            CheckpointManifest.from_dict(
                dict(base, files=[{"rel_path": 1, "size": 5, "sha256": SHA_A}])
            )
        with pytest.raises(InvalidInput):
            CheckpointManifest.from_dict(
                dict(base, files=[{"rel_path": "a", "size": 5, "sha256": 1}])
            )
        with pytest.raises(InvalidInput):
            CheckpointManifest.from_dict(dict(base, extra=["bad"]))
        parsed = CheckpointManifest.from_dict(dict(base, extra=None))
        assert parsed.extra == {}
        assert parsed.total_bytes == 5

    def test_sync_policy_grant_prefix_and_manifest_selection(self) -> None:
        with pytest.raises(InvalidInput):
            SyncPolicy(interval_s=0.0)
        with pytest.raises(InvalidInput):
            SyncPolicy(interval_s=-1.0)
        with pytest.raises(InvalidInput):
            SyncPolicy(local_max_bytes=-1)

        with pytest.raises(InvalidInput):
            PresignedGrant("a.pt", "ftp://example.com/a", 10.0, 0, 0)
        grant = PresignedGrant("a.pt", "https://example.com/a", 10, 1, 2)
        assert grant.expires_at == 10.0

        assert checkpoint_prefix(f"{INSTALL}:abcd", 1, 2) == f"runs/{INSTALL}-abcd/epoch_1/step_2"
        for bad_id in ("", "   ", cast(Any, 123), "a/b", "a\\b", "a..b", "a\x00b"):
            with pytest.raises(InvalidInput):
                checkpoint_prefix(bad_id, 0, 0)

        m_e0_s9 = CheckpointManifest("r", 0, 9, 1.0, (CheckpointFile("a", 100, SHA_A),))
        m_e1_s2 = CheckpointManifest("r", 1, 2, 1.0, (CheckpointFile("a", 99, SHA_A),))
        m_e1_s3 = CheckpointManifest("r", 1, 3, 1.0, ())
        assert not can_accept_manifest(1, 2, m_e0_s9)
        assert not can_accept_manifest(1, 2, m_e1_s2)
        assert can_accept_manifest(1, 2, m_e1_s3)
        assert can_accept_manifest(1, 5, CheckpointManifest("r", 2, 0, 1.0, ()))

        assert select_latest_manifest([], 0) is None
        assert select_latest_manifest([m_e0_s9], min_epoch=1) is None
        assert select_latest_manifest([m_e0_s9, m_e1_s2, m_e1_s3], min_epoch=1) == m_e1_s3

        policy = SyncPolicy(local_max_bytes=100)
        assert not should_use_local_pull(m_e0_s9, policy)
        assert should_use_local_pull(m_e1_s2, policy)


class TestInventoryAndPresetsKillers:
    def test_local_rows_filters_notes_owners_and_age(self) -> None:
        rates = Rates(BlockTime(6.0, "test"))
        now = 1600.0
        ready_att = AttemptRecord(
            run=RUN_A,
            epoch=0,
            state=BoxState(BoxPhase.READY),
            created=1000.0,
            runtime_deadline=4600.0,
            dseq=dseq("101"),
            gpu="a100",
            uact=100.0,
            leased_at=1000.0,
        )
        unconf_att = AttemptRecord(
            run=RUN_B,
            epoch=0,
            state=BoxState(BoxPhase.CLOSE_UNCONFIRMED),
            created=1000.0,
            runtime_deadline=4600.0,
            dseq=dseq("202"),
        )
        live_ready = _make_run(run=RUN_A, name="live1", attempts=(ready_att,))
        live_unconf = _make_run(run=RUN_B, name="unconf1", attempts=(unconf_att,))
        ended_box = _make_run(
            run=run_id(INSTALL, run_token("3333333333333333")),
            name="done1",
            ended=1500.0,
        )
        quote_run = _make_run(
            run=run_id(INSTALL, run_token("4444444444444444")),
            name="quote",
            kind="quote",
        )

        rows = local_rows(
            [ended_box, quote_run, live_ready, live_unconf],
            chain={dseq("101"): CHAIN_CLOSED, dseq("202"): "active"},
            starting={RUN_B: True},
            rates=rates,
            now=now,
        )
        assert [r.name for r in rows] == ["live1", "unconf1"]
        r_live, r_unconf = rows
        assert r_live.note == "Akash says closed; `barge gc --yes` frees the name"
        assert r_live.owner == "this machine"
        assert r_live.age_s == 600
        assert r_live.gpu == "a100"
        assert r_unconf.note == "close not confirmed; it may still bill"
        assert r_unconf.owner == "this machine, pid 42 starting it"

        dead_starter_rows = local_rows(
            [_make_run(run=RUN_B, name="unconf2", attempts=(unconf_att,))],
            chain={},
            starting={RUN_B: False},
            rates=rates,
            now=now,
        )
        assert len(dead_starter_rows) == 1
        assert dead_starter_rows[0].chain == CHAIN_UNKNOWN
        assert dead_starter_rows[0].owner == "this machine, starting process is gone"

        f_rows = foreign_rows(
            {
                dseq("101"): read_tag("", INSTALL),
                dseq("303"): read_tag("env:\n  - BARGE_RUN_ID=ac-secret://x\n", INSTALL),
            },
            ours={dseq("101")},
        )
        assert len(f_rows) == 1
        assert f_rows[0].dseq == "303"
        assert f_rows[0].owner == OWNER_LABELS[TagOwner.BARGE_UNKNOWN]

    def test_presets_and_status_risk_metrics_boundaries(self) -> None:
        assert resolve_preset(" VLLM ") is IMAGE_PRESETS["vllm"]
        with pytest.raises(InvalidInput):
            resolve_preset("nonexistent")

        default_spec = BoxSpec()
        applied = apply_preset(default_spec, "whisper")
        assert applied.image == IMAGE_PRESETS["whisper"].image
        assert applied.setup == IMAGE_PRESETS["whisper"].setup

        custom_spec = BoxSpec(image="custom:1", setup="echo hi")
        kept = apply_preset(custom_spec, "whisper")
        assert kept.image == "custom:1"
        assert kept.setup == "echo hi"
        assert IMAGE_PRESETS["whisper"].image != DEFAULT_IMAGE

        none_ckpt = status_risk_metrics(2, -5.0, 100.0, None, -10.0)
        assert none_ckpt == {
            "active_epoch": 2,
            "live_spend_usd": 0.0,
            "last_checkpoint_age_s": None,
            "max_work_at_risk_s": 0.0,
        }
        recent = status_risk_metrics(1, 1.25, 100.0, 110.0, 60.0)
        assert recent["last_checkpoint_age_s"] == 0.0
        assert recent["max_work_at_risk_s"] == 0.0
        capped = status_risk_metrics(1, 1.25, 300.0, 100.0, 60.0)
        assert capped["last_checkpoint_age_s"] == 200.0
        assert capped["max_work_at_risk_s"] == 60.0


class TestFailoverAccountingDecisionsStateTagsKillers:
    def test_failover_boundaries(self) -> None:
        assert classify_failure(Kind.OK) is FailureClass.USER_CODE_FAILURE
        assert classify_failure(Kind.JOB_FAILED, job_exit=1) is FailureClass.USER_CODE_FAILURE
        assert classify_failure(Kind.JOB_FAILED, job_exit=0) is FailureClass.USER_CODE_FAILURE
        assert classify_failure(Kind.JOB_LOST) is FailureClass.PROVIDER_DEATH
        assert classify_failure(Kind.BOX_UNREACHABLE) is FailureClass.PROVIDER_DEATH
        assert (
            classify_failure(Kind.START_FAILED, is_boot_or_setup=True) is FailureClass.IMAGE_FAILURE
        )
        assert classify_failure(Kind.BUDGET_EXCEEDED) is FailureClass.BUDGET_CAP
        assert classify_failure(Kind.CANCELLED) is FailureClass.CANCELLED

        rates = Rates(BlockTime(6.0, "test"))
        now = 1000.0
        run_unbounded = RunCost(attempts=(), budget_usd=None, max_usd_hr=1.0)
        at_min = decide_failover(
            run_unbounded,
            rates,
            now,
            now + MIN_FAILOVER_RUNTIME_S,
            FailureClass.PROVIDER_DEATH,
            current_epoch=0,
            max_epochs=2,
        )
        assert at_min.should_failover is True
        assert at_min.next_epoch == 1
        assert at_min.remaining_budget_usd is None

        below_min = decide_failover(
            run_unbounded,
            rates,
            now,
            now + MIN_FAILOVER_RUNTIME_S - 0.1,
            FailureClass.PROVIDER_DEATH,
            current_epoch=0,
            max_epochs=2,
        )
        assert below_min.should_failover is False
        assert below_min.next_epoch is None

        past_deadline = decide_failover(
            run_unbounded,
            rates,
            now + 500.0,
            now,
            FailureClass.PROVIDER_DEATH,
            current_epoch=0,
            max_epochs=2,
        )
        assert past_deadline.should_failover is False
        assert past_deadline.runtime_hours == 0.0

        at_cap = decide_failover(
            run_unbounded,
            rates,
            now,
            now + 3600.0,
            FailureClass.PROVIDER_DEATH,
            current_epoch=1,
            max_epochs=2,
        )
        assert at_cap.should_failover is False
        assert fenced_epoch_valid(2, 2) is True
        assert fenced_epoch_valid(2, 1) is False

    def test_accounting_boundaries(self) -> None:
        assert BlockTime(1.0, "lo").seconds == 1.0
        assert BlockTime(30.0, "hi").seconds == 30.0
        with pytest.raises(InvalidInput):
            BlockTime(0.99, "bad")
        with pytest.raises(InvalidInput):
            BlockTime(30.01, "bad")

        rates = Rates(BlockTime(6.0, "test"), usd_per_act=2.0)
        assert rates.uact_ceiling(0.0) == 1
        assert math.isclose(rates.usd_hr(1000.0), 1.2)

        closed_early = AttemptCost(0, BoxPhase.CLOSED, 1000.0, 100.0, 150.0, 200.0)
        assert attempt_billable_end(closed_early, 300.0) == 150.0
        closed_late = AttemptCost(0, BoxPhase.CLOSED, 1000.0, 100.0, 250.0, 200.0)
        assert attempt_billable_end(closed_late, 300.0) == 200.0
        closed_missing = AttemptCost(0, BoxPhase.CLOSED, 1000.0, 100.0, None, 200.0)
        assert attempt_billable_end(closed_missing, 180.0) == 180.0
        unconf = AttemptCost(0, BoxPhase.CLOSE_UNCONFIRMED, 1000.0, 100.0, None, 200.0)
        assert attempt_billable_end(unconf, 120.0) == 200.0

        assert (
            attempt_spend(AttemptCost(0, BoxPhase.READY, 1000.0, None, None, 200.0), rates, 150.0)
            == 0.0
        )
        assert (
            attempt_spend(AttemptCost(0, BoxPhase.READY, 0.0, 100.0, None, 200.0), rates, 150.0)
            == 0.0
        )
        assert (
            attempt_spend(AttemptCost(0, BoxPhase.READY, 1000.0, 100.0, None, 200.0), rates, 50.0)
            == 0.0
        )

        run = RunCost(attempts=(closed_early,), budget_usd=0.05, max_usd_hr=1.0)
        assert remaining_budget(RunCost((), None, 1.0), rates, 100.0) is None
        assert worst_case_spend(run, rates, 150.0) > 0.0
        assert runtime_hours_for_attempt(RunCost((), None, 1.0), rates, 100.0, 2.5) == 2.5
        assert runtime_hours_for_attempt(RunCost((), 0.0, 1.0), rates, 100.0, 2.5) == 0.0
        assert runtime_limit_hours(0.1) == 1
        assert runtime_limit_hours(1.1) == 2
        assert budget_exhausted(RunCost((), 0.0, 1.0), rates, 100.0) is True
        assert budget_exhausted(RunCost((), 1.0, 1.0), rates, 100.0) is False
        assert budget_exhausted(RunCost((), None, 1.0), rates, 100.0) is False

    def test_decisions_scoring_and_history_boundaries(self) -> None:
        now = 1_000_000.0
        rows = [
            {"provider": "", "image": "img", "closed": now - 10, "kind": "box"},
            {"provider": "p1", "image": "other", "closed": now - 10, "kind": "box"},
            {"provider": "p1", "image": "img", "closed": now - 14 * 86400 - 1, "kind": "box"},
            {
                "provider": "p1",
                "image": "img",
                "created": now - 100,
                "closed": now - 100,
                "kind": "box",
                "restarts": 2,
                "ready_after_s": 0.0,
            },
            {
                "provider": "p1",
                "image": "img",
                "closed": now - 50,
                "kind": "box",
                "phase": "close_unconfirmed",
                "boot_s": 30.0,
            },
            {
                "provider": "p2",
                "image": "img",
                "closed": now - 10,
                "kind": "box",
                "start_failed": True,
                "cause": "provider",
            },
        ]
        hist = provider_history(rows, "img", now)
        assert set(hist.keys()) == {"p1"}
        assert hist["p1"].started == 2
        assert hist["p1"].restarts_per_hour == 2.0
        assert hist["p1"].close_unconfirmed == 1
        assert hist["p1"].ready_s == 0.0
        assert hist["p1"].boot_s == 30.0

        o_p1_a = Offer("p1", "a100", 0.50, 100.0)
        o_p1_b = Offer("p1", "a100", 0.40, 80.0)
        o_p2 = Offer("p2", "a100", 0.45, 90.0)
        assert o_p1_a.to_dict()["usd_hr"] == 0.5
        assert provider_score(o_p2, 0.40, None) == (1, 0.45)
        assert provider_score(Offer("p1", "a100", 0.50, 100.0), 0.40, hist["p1"])[0] == 0
        assert provider_score(Offer("p1", "a100", 0.51, 100.0), 0.40, hist["p1"])[0] == 1
        assert rank_offers([o_p1_a], 0.40, set()) == []
        chosen_pref = choose_offer([o_p1_a, o_p1_b, o_p2], 0.50, set(), prefer="p1")
        assert chosen_pref == o_p1_b
        assert choose_offer([o_p1_a], 0.50, {"p1"}) is None

        ranked = rank_offers(
            [o_p2, o_p1_a],
            1.0,
            set(),
            {
                "p1": ProviderHistory(started=1, boot_s=10.0),
                "p2": ProviderHistory(failed_last=True),
            },
        )
        assert "started this image 1x before" in why_chosen(
            o_p1_a, ranked, {"p1": ProviderHistory(started=1, boot_s=10.0)}
        )
        assert "skipped 1 provider(s)" in why_chosen(
            o_p1_b, ranked, {"p2": ProviderHistory(failed_last=True)}
        )
        assert why_chosen(o_p2, [o_p2], {}) == ""

        assert budget_allows(1.0, 2.0, 2.0, 5.0) is True
        assert budget_allows(0.0, 0.0, 5.0 + 1e-9, 5.0) is True
        assert budget_allows(1.0, 2.0, 2.01, 5.0) is False
        assert budget_allows(10.0, 10.0, 10.0, None) is True

    def test_state_and_tags_boundaries(self) -> None:
        s0 = BoxState()
        assert not s0.terminal
        assert not s0.may_bill
        s1, e1 = transition(s0, BoxEvent.POST_SENT)
        assert s1.phase is BoxPhase.CREATING
        assert s1.may_bill
        assert e1 == (Effect.POST_DEPLOYMENT,)
        s2, e2 = transition(s1, BoxEvent.CANCEL)
        assert s2.phase is BoxPhase.CREATING
        assert s2.cancel is True
        assert e2 == ()
        s3, e3 = transition(s2, BoxEvent.DEPLOYMENT_CREATED)
        assert s3.phase is BoxPhase.CLOSING
        assert e3 == (Effect.CLOSE_DEPLOYMENT,)

        assert job_transition(JobPhase.SUBMITTED, JobEvent.AGENT_ACCEPTED) is JobPhase.RUNNING
        assert job_transition(JobPhase.SUCCEEDED, JobEvent.BOX_CLOSED) is JobPhase.SUCCEEDED
        assert job_event_from_report("running", None) is JobEvent.REPORT_RUNNING
        assert job_event_from_report("exited", 0) is JobEvent.EXIT_ZERO
        assert job_event_from_report("exited", 2) is JobEvent.EXIT_NONZERO
        assert job_event_from_report("exited", None) is JobEvent.REPORT_LOST
        assert job_event_from_report("killed", None) is JobEvent.REPORT_KILLED
        assert job_event_from_report("lost", None) is JobEvent.REPORT_LOST

        assert placement_name(None) == "dcloud"
        assert placement_name(RUN_A) == f"dcloud-{INSTALL}-1111111111111111"
        assert read_tag(f"env:\n  - BARGE_RUN_ID={RUN_A}\n", INSTALL).owner is TagOwner.THIS_INSTALL
        assert (
            read_tag(f"env:\n  - BARGE_RUN_ID={RUN_A}\n", install_id("f" * 16)).owner
            is TagOwner.OTHER_INSTALL
        )
        assert (
            read_tag(
                f"env:\n  - BARGE_RUN_ID=ac-secret://x\n  - dcloud-{INSTALL}-1111111111111111:\n",
                INSTALL,
            ).owner
            is TagOwner.THIS_INSTALL
        )
        assert (
            read_tag("env:\n  - BARGE_RUN_ID=ac-secret://x\n", INSTALL).owner
            is TagOwner.BARGE_UNKNOWN
        )
        assert read_tag("services: {}", INSTALL).owner is TagOwner.NOT_BARGE


class TestStoreDbAndOpenKillers:
    def test_db_lifecycle_guards_and_queries(self, tmp_path: Path) -> None:
        with pytest.raises(CorruptState):
            ReadStore(tmp_path)

        opened = open_store(tmp_path)
        store = opened.store
        rec = _make_run(run=RUN_A, name="alpha")
        with store.write_tx() as tx:
            tx.create_run(rec)
            tx.request_cancel(RUN_A, CancelInfo(10, "h1", 100.0, "down"))
            tx.request_cancel(RUN_A, CancelInfo(20, "h2", 200.0, "down"))
            assert tx.run(RUN_A) is not None and tx.run(RUN_A).cancel is not None
            assert tx.run(RUN_A).cancel.pid == 10
            ep0 = tx.add_attempt(RUN_A, 1000.0, 4600.0)
            assert ep0 == 0
            tx.update_attempt(RUN_A, ep0, AttemptUpdate())
            with pytest.raises(InvalidInput):
                tx.add_attempt(RUN_A, 1010.0, 4600.0)
            with pytest.raises(InvalidInput):
                tx.apply(RUN_A, 99, BoxEvent.POST_SENT)
            with pytest.raises(InvalidInput):
                tx.end_run(RUN_A, 1020.0, "too early")

            tx.apply(RUN_A, ep0, BoxEvent.POST_SENT, AttemptUpdate(dseq=dseq("777")))
            tx.apply(RUN_A, ep0, BoxEvent.DEPLOYMENT_CREATED)
            tx.apply(RUN_A, ep0, BoxEvent.CHAIN_CLOSED, AttemptUpdate(closed_at=1030.0))

            ep1 = tx.add_attempt(RUN_A, 1040.0, 4600.0)
            assert ep1 == 1
            tx.apply(RUN_A, ep1, BoxEvent.CANCEL)

            assert tx.end_run(RUN_A, 1050.0, "finished") is True
            assert tx.end_run(RUN_A, 1060.0, "again") is False
            assert tx.end_run(RUN_B, 1060.0, "missing") is False
            tx.set_note(RUN_A, "kept")
            loaded = tx.run(RUN_A)
            assert loaded is not None and loaded.note == "kept"

            job = JobRecord(RUN_A, "j1", "abc", "k1", 100.0, JobPhase.SUBMITTED)
            assert tx.record_job(job) == job
            assert (
                tx.record_job(
                    JobRecord(RUN_A, "j1", "other", "k2", 200.0, JobPhase.LOST)
                ).cmd_sha256
                == "abc"
            )
            tx.set_job_phase(RUN_A, "j1", JobPhase.SUCCEEDED, 0)
            assert tx.jobs(RUN_A)[0].phase is JobPhase.SUCCEEDED
            assert tx.latest_box(box_name("alpha")) is not None
            assert tx.live_runs() == []
            assert len(tx.runs_since(1050.0)) == 1
            assert tx.runs_since(1051.0) == []
            assert tx.run_for_dseq(dseq("777")) is not None
            assert tx.append_ledger(LedgerRow(RUN_A, 0, {"k": 1}), 1030.0) is True
            assert tx.append_ledger(LedgerRow(RUN_A, 0, {"k": 1}), 1030.0) is False
            assert tx.ledger() == [{"k": 1}]

        with store.write_tx() as tx:
            rec_alpha_2 = _make_run(
                run=run_id(INSTALL, run_token("4444444444444444")),
                name="alpha",
            )
            tx.create_run(rec_alpha_2)
            assert tx.latest_box(box_name("alpha")) is not None
            rec_b = _make_run(run=RUN_B, name="beta")
            tx.create_run(rec_b)
            assert len(tx.live_runs()) == 2
            with pytest.raises(NameTaken):
                tx.create_run(
                    _make_run(
                        run=run_id(INSTALL, run_token("3333333333333333")),
                        name="beta",
                    )
                )

        with store.write_tx() as tx:
            with pytest.raises(ReentrantWrite), store.write_tx():
                pass
            tx.set_meta("installation_tag", "bad-tag")
        with pytest.raises(CorruptState), store.write_tx() as tx:
            tx.installation()

    def test_open_legacy_import_dedup_defaults_and_repair(self, tmp_path: Path) -> None:
        legacy_root = tmp_path / "legacy"
        legacy_root.mkdir()
        (legacy_root / "installation.json").write_text(json.dumps({"id": INSTALL}))
        boxes = legacy_root / "boxes"
        intents = legacy_root / "intents"
        locks = legacy_root / "locks"
        boxes.mkdir()
        intents.mkdir()
        locks.mkdir()

        shared_rid = f"{INSTALL}:aaaa1111bbbb2222"
        (boxes / "b1.json").write_text(
            json.dumps(
                {
                    "run_id": shared_rid,
                    "name": "b1",
                    "created": 1000.0,
                    "hours": 2.0,
                    "dseq": "5001",
                    "provider": None,
                    "gpu": None,
                    "url": None,
                    "token": None,
                    "boot_id": None,
                }
            )
        )
        (boxes / "b2_dup.json").write_text(
            json.dumps({"run_id": shared_rid, "name": "b2_dup", "created": 1000.0})
        )
        (boxes / "closed.json").write_text(
            json.dumps({"run_id": f"{INSTALL}:cccc3333dddd4444", "closed": True})
        )
        (boxes / "nondict.json").write_text(json.dumps([1, 2, 3]))
        (intents / "i_dup.json").write_text(
            json.dumps({"run_id": shared_rid, "name": "b1", "created": 1000.0})
        )
        (intents / "i_quote.json").write_text(
            json.dumps(
                {"run_id": f"{INSTALL}:eeee5555ffff6666", "name": "quote", "created": 1000.0}
            )
        )
        (legacy_root / "ledger.jsonl").write_text('{"ok": 1}\nnot-json\n[1]\n')

        held_lock = locks / "held.lock"
        unheld_lock = locks / "stale.lock"
        unheld_lock.write_text("")
        fd = os.open(held_lock, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            opened = open_store(legacy_root)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

        assert opened.imported["runs"] == 3
        assert opened.imported["ledger_rows"] == 1
        assert held_lock.exists()
        assert not unheld_lock.exists()

        with opened.store.write_tx() as tx:
            loaded = tx.run(run_id(INSTALL, run_token("aaaa1111bbbb2222")))
            assert loaded is not None
            assert loaded.deadline == 1000.0 + 3.0 * 3600
            att = loaded.attempts[0]
            assert att.state.phase is BoxPhase.BIDDING
            assert att.provider == ""
            assert att.gpu == ""
            assert att.url == ""
            assert att.token == ""
            assert att.boot_id == ""

        empty_root = tmp_path / "empty_repair"
        empty_root.mkdir()
        with pytest.raises(CorruptState):
            repair(empty_root, None)

        (legacy_root / ID_FILE).unlink()
        rep = repair(legacy_root, None)
        assert rep["installation"] == INSTALL
        assert "mirror rewritten" in rep["source"]
        assert (legacy_root / ID_FILE).read_text().strip() == f"{INSTALL} {id_tag(INSTALL)}"

        (legacy_root / DB_NAME).write_bytes(b"corrupt")
        (legacy_root / ID_FILE).write_text("bad mirror")
        rep2 = repair(legacy_root, INSTALL)
        assert rep2["installation"] == INSTALL
        assert rep2["source"] == "explicit"

    def test_redteam_and_boundary_mutation_killers(self, tmp_path: Path) -> None:
        import sqlite3

        from barge.kernel.decisions import WARM_PREMIUM, choose_offer, provider_score, why_chosen
        from barge.store.db import _is_busy
        from barge.store.open import _disambiguate_box_name, _lock_held

        # checkpoint.from_dict type guards (lines 101, 111, 121)
        bad_root: Any = "not-a-mapping"
        with pytest.raises(InvalidInput):
            CheckpointManifest.from_dict(bad_root)
        base_doc: dict[str, Any] = {
            "run_id": "inst:run",
            "epoch": 0,
            "step": 1,
            "created_at": 100.0,
            "files": ["not-a-mapping"],
        }
        with pytest.raises(InvalidInput):
            CheckpointManifest.from_dict(base_doc)
        bad_sha_doc = {
            **base_doc,
            "files": [{"rel_path": "w.bin", "size": 1, "sha256": 12345}],
        }
        with pytest.raises(InvalidInput):
            CheckpointManifest.from_dict(bad_sha_doc)

        # decisions boundaries (lines 98, 143, 151)
        cheapest = 1.0
        boundary_offer = Offer("p1", "a100", cheapest * WARM_PREMIUM + 1e-9, 100.0)
        warm_hist = ProviderHistory(started=2, boot_s=15.0)
        assert provider_score(boundary_offer, cheapest, warm_hist)[0] == 0

        o_cheap = Offer("p_cheap", "a100", 1.0, 100.0)
        o_pref = Offer("p_pref", "a100", 1.5, 150.0)
        chosen_pref = choose_offer([o_cheap, o_pref], 2.0, set(), prefer="p_pref")
        assert chosen_pref is not None and chosen_pref.provider == "p_pref"
        assert why_chosen(o_cheap, [o_cheap, o_pref], {"p_cheap": warm_hist}) == ""

        # store/db._is_busy (lines 50, 53)
        assert _is_busy(sqlite3.DatabaseError("database is locked")) is False
        assert _is_busy(sqlite3.OperationalError("database is locked")) is True
        assert _is_busy(sqlite3.OperationalError("database is busy")) is True
        assert _is_busy(sqlite3.OperationalError("no such table")) is False

        # store/open._disambiguate_box_name max-len trim & _lock_held missing (lines 132, 280)
        assert _lock_held(tmp_path / "missing.lock") is False
        opened = open_store(tmp_path / "disambig")
        with opened.store.write_tx() as tx:
            long_name = box_name("a" * 63)
            rid = run_id(opened.installation, run_token("1111222233334444"))
            disamb = _disambiguate_box_name(tx, long_name, rid)
            assert len(disamb) <= 63
            assert disamb.endswith("-33334444")
