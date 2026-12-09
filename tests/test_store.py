from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path

from fakes import world

from barge.kernel.ids import BoxName, InstallId, RunId, box_name, install_id, run_id, run_token
from barge.kernel.outcome import CorruptState, InvalidInput
from barge.kernel.records import AttemptUpdate, CancelInfo, LedgerRow, Owner, RunRecord
from barge.kernel.spec import BoxSpec
from barge.kernel.state import BoxEvent, BoxPhase
from barge.store.db import DB_NAME, ID_FILE, NameTaken, ReentrantWrite, WriteStore
from barge.store.open import open_store, repair
from barge.workflows.env import NetworkInsideWriteTx


def _run(install: InstallId, name: str, token: str = "aaaaaaaaaaaaaaaa") -> RunRecord:
    return RunRecord(
        run=run_id(install, run_token(token)),
        name=box_name(name),
        kind="box",
        spec=BoxSpec(gpus=0, cpu=1, mem="1Gi", disk="2Gi", hours=1, max_usd_hr=0.05),
        created=1000.0,
        deadline=4600.0,
        owner=Owner(1, "", "host"),
    )


class StoreTransactionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.opened = open_store(self.root)
        self.store: WriteStore = self.opened.store
        self.install = self.opened.installation

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_reentrant_write_tx_raises_immediately(self) -> None:
        with self.store.write_tx(), self.assertRaises(ReentrantWrite), self.store.write_tx():
            pass

    def test_network_inside_write_tx_raises(self) -> None:
        with world() as w, w.env.writer().write_tx(), self.assertRaises(NetworkInsideWriteTx):
            w.env.console().active().call(5.0)

    def test_name_claim_allows_at_most_one_live_box(self) -> None:
        first = _run(self.install, "exp1", "1111111111111111")
        second = _run(self.install, "exp1", "2222222222222222")
        with self.store.write_tx() as tx:
            tx.create_run(first)
        with self.store.write_tx() as tx, self.assertRaises(NameTaken):
            tx.create_run(second)

    def test_closed_survives_a_late_writer(self) -> None:
        rec = _run(self.install, "x")
        with self.store.write_tx() as tx:
            tx.create_run(rec)
            epoch = tx.add_attempt(rec.run, 1000.0, 4600.0)
            tx.apply(rec.run, epoch, BoxEvent.POST_SENT)
            tx.apply(rec.run, epoch, BoxEvent.DEPLOYMENT_CREATED)
            tx.apply(rec.run, epoch, BoxEvent.CHAIN_CLOSED, AttemptUpdate(closed_at=1010.0))
            after, effects = tx.apply(
                rec.run, epoch, BoxEvent.LEASE_CREATED, AttemptUpdate(provider="late")
            )
            self.assertEqual(BoxPhase.CLOSED, after.phase)
            self.assertEqual((), effects)
            self.assertEqual("", after.provider)

    def test_cancel_is_monotonic(self) -> None:
        rec = _run(self.install, "c")
        with self.store.write_tx() as tx:
            tx.create_run(rec)
            tx.request_cancel(rec.run, CancelInfo(11, "host-a", 100.0, "down"))
            tx.request_cancel(rec.run, CancelInfo(22, "host-b", 200.0, "second"))
            loaded = tx.run(rec.run)
            assert loaded is not None and loaded.cancel is not None
            self.assertEqual(11, loaded.cancel.pid)
            self.assertEqual("host-a", loaded.cancel.host)

    def test_concurrent_updates_never_raise(self) -> None:
        rec = _run(self.install, "conc")
        with self.store.write_tx() as tx:
            tx.create_run(rec)
            epoch = tx.add_attempt(rec.run, 1000.0, 4600.0)
            tx.apply(rec.run, epoch, BoxEvent.POST_SENT)
            tx.apply(rec.run, epoch, BoxEvent.DEPLOYMENT_CREATED)

        errors: list[BaseException] = []

        def writer(idx: int) -> None:
            try:
                for _ in range(15):
                    with self.store.write_tx() as tx:
                        tx.apply(rec.run, epoch, BoxEvent.CHAIN_ACTIVE)
                        tx.set_note(rec.run, f"w{idx}")
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(15)
        self.assertEqual([], errors)

    def test_ledger_rows_are_idempotent_per_run_and_epoch(self) -> None:
        row = LedgerRow(RunId(f"{self.install}:aaaaaaaaaaaaaaaa"), 0, {"est_cost_usd": 0.12})
        with self.store.write_tx() as tx:
            self.assertTrue(tx.append_ledger(row, 1000.0))
            self.assertFalse(tx.append_ledger(row, 1001.0))
            self.assertEqual(1, len(tx.ledger()))

    def test_cannot_end_run_while_attempt_is_not_terminal(self) -> None:
        rec = _run(self.install, "live")
        with self.store.write_tx() as tx:
            tx.create_run(rec)
            tx.add_attempt(rec.run, 1000.0, 4600.0)
            with self.assertRaises(InvalidInput):
                tx.end_run(rec.run, 1010.0, "too early")


class IdentityAndMigrationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_corrupt_installation_id_fails_closed_and_repairs(self) -> None:
        opened = open_store(self.root)
        original = opened.installation
        (self.root / ID_FILE).write_text("tampered deadbeef\n")
        with self.assertRaises(CorruptState):
            open_store(self.root)
        repaired = repair(self.root, None)
        self.assertEqual(original, repaired["installation"])
        self.assertEqual(original, open_store(self.root).installation)

    def test_corrupt_database_repairs_from_mirror_or_explicit_id(self) -> None:
        opened = open_store(self.root)
        original = opened.installation
        (self.root / DB_NAME).write_bytes(b"not a sqlite file")
        with self.assertRaises(CorruptState):
            open_store(self.root)
        report = repair(self.root, None)
        self.assertEqual(original, report["installation"])
        self.assertEqual("mirror", report["source"])
        self.assertEqual(original, open_store(self.root).installation)

        (self.root / DB_NAME).write_bytes(b"corrupt again")
        (self.root / ID_FILE).unlink()
        with self.assertRaises(CorruptState):
            repair(self.root, None)
        explicit = install_id("fedcba9876543210")
        report2 = repair(self.root, explicit)
        self.assertEqual(explicit, report2["installation"])
        self.assertEqual("explicit", report2["source"])

    def test_legacy_state_without_id_refuses_to_mint_new_id(self) -> None:
        boxes = self.root / "boxes"
        boxes.mkdir()
        (boxes / "old.json").write_text(json.dumps({"name": "old", "dseq": "42"}))
        with self.assertRaises(CorruptState):
            open_store(self.root)

    def test_legacy_state_imports_into_sqlite_and_quarantines(self) -> None:
        legacy_id = "1234567890abcdef"
        (self.root / "installation.json").write_text(json.dumps({"id": legacy_id}))
        boxes = self.root / "boxes"
        boxes.mkdir()
        (boxes / "gpu1.json").write_text(
            json.dumps(
                {
                    "name": "gpu1",
                    "run_id": f"{legacy_id}:1111222233334444",
                    "dseq": "999",
                    "provider": "akash1prov",
                    "url": "https://box.example",
                    "token": "tok",
                    "created": 100.0,
                }
            )
        )
        (self.root / "ledger.jsonl").write_text(
            json.dumps({"id": "old", "est_cost_usd": 0.2}) + "\n"
        )
        opened = open_store(self.root)
        self.assertEqual(legacy_id, opened.installation)
        self.assertEqual(1, opened.imported["runs"])
        self.assertEqual(1, opened.imported["ledger_rows"])
        reader = opened.store.reader()
        try:
            live = reader.live_box(BoxName("gpu1"))
            assert live is not None
            self.assertEqual(BoxPhase.READY, live.current.phase if live.current else None)
            self.assertEqual(1, len(reader.ledger()))
        finally:
            reader.close()
        self.assertTrue((self.root / "legacy-0.1").is_dir())
        self.assertFalse((self.root / "boxes").exists())


if __name__ == "__main__":
    unittest.main()
