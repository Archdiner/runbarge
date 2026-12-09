from __future__ import annotations

import contextlib
import fcntl
import io as stdio
import json
import os
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest
from fakes import FAST, KEY, Deployment, FakeAkash, FakeClock

from barge.kernel.ids import BoxName, RunId, install_id
from barge.kernel.outcome import EXIT_CODES, CorruptState, Kind
from barge.kernel.settings import Settings
from barge.kernel.state import BoxPhase
from barge.store.db import DB_NAME, ID_FILE, id_tag
from barge.store.liveness import owner_running
from barge.store.open import open_store, repair
from barge.surfaces.bootstrap import agent_source
from barge.surfaces.cli import main as cli_main
from barge.workflows.env import WriteEnv
from barge.workflows.read import boxes as read_boxes
from barge.workflows.write import down as write_down
from barge.workflows.write.lifecycle import reconcile

LEGACY_ID = "1234567890abcdef"
READY_RUN = f"{LEGACY_ID}:1111222233334444"
STARTING_RUN = f"{LEGACY_ID}:2222333344445555"


def _lock_name(rid: str) -> str:
    return rid.replace(":", "-") + ".lock"


def _hold_lock(path: Path) -> int:
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def _release_lock(fd: int) -> None:
    fcntl.flock(fd, fcntl.LOCK_UN)
    os.close(fd)


def _env(root: Path, akash: FakeAkash, clock: FakeClock) -> WriteEnv:
    settings = Settings(state_dir=root, **FAST)
    opened = open_store(root)
    return WriteEnv(
        settings=settings,
        installation=opened.installation,
        clock=clock,
        transport=akash,
        api_key=KEY,
        agent_source=agent_source(),
        say=lambda _message: None,
        version="test",
    )


def _write_full_legacy(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "installation.json").write_text(json.dumps({"id": LEGACY_ID}))
    boxes = root / "boxes"
    boxes.mkdir()
    (boxes / "ready1.json").write_text(
        json.dumps(
            {
                "name": "ready1",
                "run_id": READY_RUN,
                "url": "http://127.0.0.1:8081",
                "dseq": "1000001",
                "provider": "akash1provideraaaaaaaa",
                "token": "tok-ready",
                "spec": {
                    "gpus": 0,
                    "cpu": 1,
                    "mem": "1Gi",
                    "disk": "2Gi",
                    "hours": 1,
                    "max_usd_hr": 0.05,
                },
                "uact": 50.0,
                "leased_at": 100.0,
                "boot_id": "boot-ready",
                "restarts": 1,
                "created": 100.0,
            }
        )
    )
    (boxes / "starting1.json").write_text(
        json.dumps(
            {
                "name": "starting1",
                "run_id": STARTING_RUN,
                "dseq": "1000002",
                "provider": "akash1providerbbbbbbbb",
                "created": 100.0,
            }
        )
    )
    (boxes / "closed1.json").write_text(
        json.dumps(
            {
                "name": "closed1",
                "run_id": f"{LEGACY_ID}:3333444455556666",
                "dseq": "1000003",
                "closed": 1234.0,
            }
        )
    )
    intents = root / "intents"
    intents.mkdir()
    (intents / "boxintent.json").write_text(
        json.dumps(
            {
                "name": "pendingbox",
                "run_id": f"{LEGACY_ID}:4444555566667777",
                "dseq": "1000004",
                "created": 100.0,
            }
        )
    )
    (intents / "quoteintent.json").write_text(
        json.dumps(
            {
                "name": "quote",
                "run_id": f"{LEGACY_ID}:5555666677778888",
                "created": 100.0,
            }
        )
    )
    (root / "ledger.jsonl").write_text(
        '{"id": "old1", "est_cost_usd": 0.1, "closed": 101.0}\n'
        '{"id": "old2", "est_cost_usd": 0.2, "closed": 102.0}\n'
        "this line is not json\n"
        '{"id": "old3", "est_cost_usd": 0.3, "closed": 103.0}\n'
    )
    locks = root / "locks"
    locks.mkdir()
    (locks / _lock_name(STARTING_RUN)).write_text("")


def _write_starting_box(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "installation.json").write_text(json.dumps({"id": LEGACY_ID}))
    boxes = root / "boxes"
    boxes.mkdir()
    (boxes / "starting1.json").write_text(
        json.dumps(
            {
                "name": "starting1",
                "run_id": STARTING_RUN,
                "dseq": "1000002",
                "provider": "akash1providerbbbbbbbb",
                "created": 100.0,
            }
        )
    )
    locks = root / "locks"
    locks.mkdir()
    (locks / _lock_name(STARTING_RUN)).write_text("")


def _run_main(argv: list[str], state_dir: Path) -> tuple[int, str, str]:
    env = {
        "BARGE_STATE_DIR": str(state_dir),
        "BARGE_NO_UPDATE_CHECK": "1",
        "AKASH_API_KEY": "",
        "BARGE_LIVE": "",
        "AKASH_CANARY_API_KEY": "",
    }
    out = stdio.StringIO()
    err = stdio.StringIO()
    with (
        patch.dict(os.environ, env, clear=False),
        contextlib.redirect_stdout(out),
        contextlib.redirect_stderr(err),
    ):
        code = cli_main.main(argv)
    return code, out.getvalue(), err.getvalue()


def _live_box(root: Path, name: str) -> tuple[BoxPhase | None, bool]:
    opened = open_store(root)
    reader = opened.store.reader()
    try:
        record = reader.live_box(BoxName(name))
    finally:
        reader.close()
    if record is None:
        return None, False
    phase = record.current.phase if record.current is not None else None
    return phase, record.ended is None


def test_full_010_migration_imports_quarantines_and_serves(tmp_path: Path) -> None:
    root = tmp_path / "state"
    _write_full_legacy(root)

    opened = open_store(root)
    assert opened.installation == LEGACY_ID
    assert opened.imported["runs"] == 4
    assert opened.imported["ledger_rows"] == 3

    value, tag = (root / ID_FILE).read_text().split()
    assert value == LEGACY_ID
    assert id_tag(value) == tag

    reader = opened.store.reader()
    try:
        ready = reader.live_box(BoxName("ready1"))
        starting = reader.live_box(BoxName("starting1"))
        pending = reader.live_box(BoxName("pendingbox"))
        assert ready is not None and ready.current is not None
        assert ready.current.phase is BoxPhase.READY
        assert ready.current.url == "http://127.0.0.1:8081"
        assert ready.current.token == "tok-ready"
        assert ready.current.boot_id == "boot-ready"
        assert ready.current.restarts == 1
        assert ready.current.uact == 50.0
        assert ready.current.leased_at == 100.0
        assert ready.current.dseq == "1000001"
        assert starting is not None and starting.current is not None
        assert starting.current.phase is BoxPhase.LEASED
        assert pending is not None and pending.current is not None
        assert pending.current.phase is BoxPhase.BIDDING
        quote = reader.run(RunId(f"{LEGACY_ID}:5555666677778888"))
        assert quote is not None and quote.kind == "quote"
        assert quote.current is not None and quote.current.phase is BoxPhase.CREATE_UNKNOWN
        assert reader.live_box(BoxName("closed1")) is None
        assert len(reader.ledger()) == 3
    finally:
        reader.close()

    home = root / "legacy-0.1"
    assert home.is_dir()
    assert not (root / "boxes").exists()
    assert not (root / "intents").exists()
    assert not (root / "installation.json").exists()
    assert not (root / "ledger.jsonl").exists()
    assert (home / "boxes" / "closed1.json").exists()
    assert (home / "locks" / _lock_name(STARTING_RUN)).exists()

    clock = FakeClock()
    akash = FakeAkash(clock, tmp_path)
    akash.deployments["1000001"] = Deployment("1000001", "", state="active")
    env = _env(root, akash, clock)

    listing = read_boxes.ls(env, env.budget(120))
    assert listing.kind is Kind.OK
    assert listing.data["ours_open"] == 3

    closed = write_down.down(env, BoxName("ready1"), env.budget(120))
    assert closed.kind is Kind.OK
    assert closed.data["closed"] is True

    reader = env.reader()
    try:
        record = reader.latest_box(BoxName("ready1"))
        assert record is not None and record.ended is not None
    finally:
        reader.close()

    reopened = open_store(root)
    reader2 = reopened.store.reader()
    try:
        assert len(reader2.ledger()) >= 3
        assert len([r for r in reader2.live_runs() if r.kind == "box"]) == 2
    finally:
        reader2.close()


def test_held_lock_survives_migration_and_reconcile(tmp_path: Path) -> None:
    root = tmp_path / "state"
    _write_starting_box(root)
    lock_path = root / "locks" / _lock_name(STARTING_RUN)
    fd = _hold_lock(lock_path)
    try:
        opened = open_store(root)
        assert opened.installation == LEGACY_ID
        assert lock_path.exists()
        assert (root / "locks").is_dir()
        assert owner_running(root, RunId(STARTING_RUN)) is True

        clock = FakeClock()
        akash = FakeAkash(clock, tmp_path)
        env = _env(root, akash, clock)
        out = reconcile(env, env.budget(120), apply_changes=True)
        assert out.closed == []
        assert out.freed == []

        reader = env.reader()
        try:
            record = reader.live_box(BoxName("starting1"))
            assert record is not None and record.ended is None
            assert record.current is not None and record.current.phase is BoxPhase.LEASED
        finally:
            reader.close()
    finally:
        _release_lock(fd)


def test_unheld_lock_is_quarantined_and_starter_seen_dead(tmp_path: Path) -> None:
    root = tmp_path / "state"
    _write_starting_box(root)
    open_store(root)
    assert not (root / "locks").exists()
    assert (root / "legacy-0.1" / "locks" / _lock_name(STARTING_RUN)).exists()
    assert owner_running(root, RunId(STARTING_RUN)) is False


@pytest.mark.parametrize(
    "content",
    [
        '{"id": "1234567890abcdef',
        "not json at all",
        '{"id": "zzzzzzzzzzzzzzzz"}',
    ],
)
def test_corrupt_installation_json_fails_closed(tmp_path: Path, content: str) -> None:
    root = tmp_path / "state"
    root.mkdir()
    (root / "installation.json").write_text(content)
    with pytest.raises(CorruptState):
        open_store(root)
    assert not (root / ID_FILE).exists()


def test_cli_doctor_repair_recovers_corrupt_installation_json(tmp_path: Path) -> None:
    root = tmp_path / "state"
    root.mkdir()
    (root / "installation.json").write_text('{"id": "1234567890abcdef')
    code, out, _ = _run_main(["doctor", "--repair", "--install-id", LEGACY_ID, "--json"], root)
    assert code == 0
    doc = json.loads(out)
    assert doc["exit_code"] == 0
    assert doc["outcome"] == Kind.OK.value
    assert doc["installation"] == LEGACY_ID
    assert open_store(root).installation == LEGACY_ID


def test_cli_ls_fails_closed_on_corrupt_state(tmp_path: Path) -> None:
    root = tmp_path / "state"
    root.mkdir()
    (root / "installation.json").write_text('{"id": "bad')
    code, out, _ = _run_main(["ls", "--json"], root)
    assert code == EXIT_CODES[Kind.CORRUPT_STATE]
    doc = json.loads(out)
    assert doc["exit_code"] == EXIT_CODES[Kind.CORRUPT_STATE]
    assert doc["outcome"] == Kind.CORRUPT_STATE.value


def test_missing_installation_json_with_legacy_state_fails_closed(tmp_path: Path) -> None:
    root = tmp_path / "state"
    boxes = root / "boxes"
    boxes.mkdir(parents=True)
    (boxes / "old.json").write_text(json.dumps({"name": "old", "dseq": "42"}))
    with pytest.raises(CorruptState):
        open_store(root)
    assert not (root / ID_FILE).exists()


def test_corrupt_box_and_intent_quarantined_while_siblings_import(tmp_path: Path) -> None:
    root = tmp_path / "state"
    root.mkdir(parents=True)
    (root / "installation.json").write_text(json.dumps({"id": LEGACY_ID}))
    boxes = root / "boxes"
    boxes.mkdir()
    (boxes / "broken.json").write_text("{ not json")
    (boxes / "good.json").write_text(
        json.dumps(
            {
                "name": "good",
                "run_id": f"{LEGACY_ID}:7777888899990000",
                "dseq": "1000005",
                "created": 100.0,
            }
        )
    )
    intents = root / "intents"
    intents.mkdir()
    (intents / "brokenintent.json").write_text("{ also not json")

    opened = open_store(root)
    assert opened.imported["runs"] == 1
    corrupt = [Path(p).name for p in opened.imported["corrupt"]]
    assert "broken.json" in corrupt
    assert "brokenintent.json" in corrupt
    assert (root / "legacy-0.1" / "corrupt" / "broken.json").exists()
    assert (root / "legacy-0.1" / "corrupt" / "brokenintent.json").exists()

    phase, live = _live_box(root, "good")
    assert phase is BoxPhase.BIDDING
    assert live


def test_corrupt_database_repairs_from_mirror_via_cli(tmp_path: Path) -> None:
    root = tmp_path / "state"
    root.mkdir()
    opened = open_store(root)
    original = opened.installation
    (root / DB_NAME).write_bytes(b"not a sqlite file")
    with pytest.raises(CorruptState):
        open_store(root)

    code, out, _ = _run_main(["doctor", "--repair", "--json"], root)
    assert code == 0
    doc = json.loads(out)
    assert doc["installation"] == original
    assert doc["source"] == "mirror"
    assert list(root.glob(f"{DB_NAME}.corrupt-*"))
    assert open_store(root).installation == original


def test_mismatched_mirror_repairs_from_database(tmp_path: Path) -> None:
    root = tmp_path / "state"
    root.mkdir()
    opened = open_store(root)
    original = opened.installation
    (root / ID_FILE).write_text(f"{LEGACY_ID} {id_tag(LEGACY_ID)}\n")
    with pytest.raises(CorruptState):
        open_store(root)

    report = repair(root, None)
    assert report["installation"] == original
    assert report["source"] == "database, mirror rewritten"
    assert open_store(root).installation == original


def test_both_database_and_mirror_corrupt_needs_explicit_id(tmp_path: Path) -> None:
    root = tmp_path / "state"
    root.mkdir()
    open_store(root)
    (root / DB_NAME).write_bytes(b"garbage")
    (root / ID_FILE).write_text("tampered notatag\n")
    with pytest.raises(CorruptState):
        open_store(root)
    with pytest.raises(CorruptState):
        repair(root, None)

    explicit = install_id("fedcba9876543210")
    report = repair(root, explicit)
    assert report["installation"] == explicit
    assert report["source"] == "explicit"
    assert open_store(root).installation == explicit


def test_newer_schema_version_refuses_to_open(tmp_path: Path) -> None:
    root = tmp_path / "state"
    root.mkdir()
    open_store(root)
    conn = sqlite3.connect(root / DB_NAME)
    conn.execute("UPDATE meta SET value = '999' WHERE key = 'schema_version'")
    conn.commit()
    conn.close()

    with pytest.raises(CorruptState) as exc_info:
        open_store(root)
    assert "barge update" in str(exc_info.value)
