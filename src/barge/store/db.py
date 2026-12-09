from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, final

from ..kernel.ids import BoxName, Dseq, InstallId, RunId, install_id
from ..kernel.outcome import CorruptState, InvalidInput
from ..kernel.records import (
    AttemptRecord,
    AttemptUpdate,
    CancelInfo,
    JobRecord,
    LedgerRow,
    Owner,
    RunRecord,
)
from ..kernel.spec import BoxSpec
from ..kernel.state import (
    BoxEvent,
    BoxPhase,
    BoxState,
    ChainObs,
    Effect,
    JobPhase,
    ProviderObs,
    transition,
)
from .schema import DDL, SCHEMA_VERSION

DB_NAME = "store.db"
ID_FILE = "installation.id"
TAG_SALT = "barge-installation-v1:"
BUSY_TIMEOUT_MS = 15000
REPAIR = "barge doctor --repair"
BUSY_MESSAGE = (
    "the barge state database is busy (another barge process holds a write lock); retry shortly"
)

_local = threading.local()


def _is_busy(exc: sqlite3.DatabaseError) -> bool:
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def id_tag(value: str) -> str:
    return hashlib.sha256((TAG_SALT + value).encode()).hexdigest()


class ReentrantWrite(RuntimeError):
    pass


class NameTaken(Exception):
    def __init__(self, existing: RunId) -> None:
        super().__init__(existing)
        self.existing = existing


def in_write_tx() -> bool:
    return bool(getattr(_local, "depth", 0))


def _connect(path: Path, readonly: bool) -> sqlite3.Connection:
    try:
        if readonly:
            conn = sqlite3.connect(
                f"file:{path}?mode=ro",
                uri=True,
                isolation_level=None,
                timeout=BUSY_TIMEOUT_MS / 1000,
            )
        else:
            conn = sqlite3.connect(str(path), isolation_level=None, timeout=BUSY_TIMEOUT_MS / 1000)
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA foreign_keys = ON")
        if not readonly:
            conn.execute("PRAGMA synchronous = FULL")
        return conn
    except sqlite3.DatabaseError as exc:
        if _is_busy(exc):
            raise InvalidInput(BUSY_MESSAGE) from None
        raise CorruptState(
            f"the barge state database {path} cannot be opened ({exc})",
            [REPAIR],
        ) from None


def _attempt(row: sqlite3.Row) -> AttemptRecord:
    return AttemptRecord(
        run=RunId(row["run_id"]),
        epoch=int(row["epoch"]),
        state=BoxState(
            BoxPhase(row["phase"]),
            ChainObs(row["chain"]),
            ProviderObs(row["provider_obs"]),
            bool(row["cancel"]),
        ),
        created=float(row["created"]),
        runtime_deadline=float(row["runtime_deadline"]),
        dseq=Dseq(row["dseq"]) if row["dseq"] else None,
        provider=row["provider"],
        gpu=row["gpu"],
        uact=float(row["uact"]),
        leased_at=row["leased_at"],
        ready_at=row["ready_at"],
        closed_at=row["closed_at"],
        url=row["url"],
        token=row["token"],
        boot_id=row["boot_id"],
        restarts=int(row["restarts"]),
        cause=row["cause"],
        reason=row["reason"],
    )


class _Reader:
    conn: sqlite3.Connection

    def _one(self, sql: str, args: tuple[Any, ...] = ()) -> sqlite3.Row | None:
        row = self.conn.execute(sql, args).fetchone()
        return row if isinstance(row, sqlite3.Row) else None

    def _all(self, sql: str, args: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        return list(self.conn.execute(sql, args).fetchall())

    def meta(self, key: str) -> str | None:
        row = self._one("SELECT value FROM meta WHERE key = ?", (key,))
        return None if row is None else str(row["value"])

    def installation(self) -> InstallId:
        value = self.meta("installation_id")
        tag = self.meta("installation_tag")
        if value is None or tag is None or id_tag(value) != tag:
            raise CorruptState(
                "the installation id in the barge state database fails its integrity check; "
                "barge will not guess a new one, because that would orphan every box this "
                "machine owns",
                [REPAIR],
            )
        try:
            return install_id(value)
        except InvalidInput:
            raise CorruptState("the stored installation id is malformed", [REPAIR]) from None

    def _run(self, row: sqlite3.Row) -> RunRecord:
        attempts = tuple(
            _attempt(a)
            for a in self._all(
                "SELECT * FROM attempts WHERE run_id = ? ORDER BY epoch", (row["run_id"],)
            )
        )
        cancel_raw = row["cancel"]
        cancel = None
        if cancel_raw:
            data = json.loads(cancel_raw)
            cancel = CancelInfo(
                int(data["pid"]), str(data["host"]), float(data["at"]), str(data["by"])
            )
        return RunRecord(
            run=RunId(row["run_id"]),
            name=BoxName(row["name"]),
            kind=row["kind"],
            spec=BoxSpec.from_dict(json.loads(row["spec"])),
            created=float(row["created"]),
            deadline=float(row["deadline"]),
            owner=Owner(int(row["owner_pid"]), row["owner_start"], row["owner_host"]),
            attempts=attempts,
            cancel=cancel,
            ended=row["ended"],
            note=row["note"],
        )

    def run(self, run: RunId) -> RunRecord | None:
        row = self._one("SELECT * FROM runs WHERE run_id = ?", (run,))
        return None if row is None else self._run(row)

    def live_box(self, name: BoxName) -> RunRecord | None:
        row = self._one(
            "SELECT * FROM runs WHERE name = ? AND kind = 'box' AND ended IS NULL", (name,)
        )
        return None if row is None else self._run(row)

    def latest_box(self, name: BoxName) -> RunRecord | None:
        row = self._one(
            "SELECT * FROM runs WHERE name = ? AND kind = 'box' "
            "ORDER BY (ended IS NULL) DESC, created DESC LIMIT 1",
            (name,),
        )
        return None if row is None else self._run(row)

    def live_runs(self) -> list[RunRecord]:
        return [
            self._run(r)
            for r in self._all("SELECT * FROM runs WHERE ended IS NULL ORDER BY created")
        ]

    def runs_since(self, since: float) -> list[RunRecord]:
        return [
            self._run(r)
            for r in self._all(
                "SELECT * FROM runs WHERE ended IS NULL OR ended >= ? ORDER BY created", (since,)
            )
        ]

    def run_for_dseq(self, which: Dseq) -> RunRecord | None:
        row = self._one("SELECT run_id FROM attempts WHERE dseq = ?", (which,))
        return None if row is None else self.run(RunId(row["run_id"]))

    def jobs(self, run: RunId) -> list[JobRecord]:
        return [
            JobRecord(
                run=RunId(r["run_id"]),
                name=r["name"],
                cmd_sha256=r["cmd_sha256"],
                idempotency_key=r["idempotency_key"],
                submitted=float(r["submitted"]),
                phase=JobPhase(r["phase"]),
                exit_code=r["exit_code"],
            )
            for r in self._all("SELECT * FROM jobs WHERE run_id = ? ORDER BY submitted", (run,))
        ]

    def ledger(self) -> list[dict[str, Any]]:
        out = []
        for r in self._all("SELECT row FROM ledger ORDER BY id"):
            data = json.loads(r["row"])
            if isinstance(data, dict):
                out.append(data)
        return out


@final
class WriteTx(_Reader):
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def create_run(self, record: RunRecord) -> None:
        if record.kind == "box":
            live = self.live_box(record.name)
            if live is not None:
                raise NameTaken(live.run)
        self.conn.execute(
            "INSERT INTO runs (run_id, name, kind, spec, created, deadline, owner_pid, "
            "owner_start, owner_host, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                record.run,
                record.name,
                record.kind,
                json.dumps(record.spec.to_dict(), sort_keys=True),
                record.created,
                record.deadline,
                record.owner.pid,
                record.owner.start,
                record.owner.host,
                record.note,
            ),
        )

    def add_attempt(self, run: RunId, created: float, runtime_deadline: float) -> int:
        run_row = self._one("SELECT ended FROM runs WHERE run_id = ?", (run,))
        if run_row is None:
            raise CorruptState(f"run {run} does not exist; cannot add an attempt")
        if run_row["ended"] is not None:
            raise CorruptState(f"run {run} is already ended; cannot add an attempt")
        row = self._one(
            "SELECT COALESCE(MAX(epoch), -1) AS e FROM attempts WHERE run_id = ?", (run,)
        )
        epoch = int(row["e"]) + 1 if row is not None else 0
        previous = self._one(
            "SELECT phase FROM attempts WHERE run_id = ? AND epoch = ?", (run, epoch - 1)
        )
        if previous is not None and BoxPhase(previous["phase"]) not in (
            BoxPhase.CLOSED,
            BoxPhase.ABANDONED,
        ):
            raise InvalidInput(f"run {run} attempt {epoch - 1} is still {previous['phase']}")
        self.conn.execute(
            "INSERT INTO attempts (run_id, epoch, phase, chain, provider_obs, created, "
            "runtime_deadline) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                run,
                epoch,
                BoxPhase.INTENT.value,
                ChainObs.UNKNOWN.value,
                ProviderObs.UNSEEN.value,
                created,
                runtime_deadline,
            ),
        )
        return epoch

    def update_attempt(self, run: RunId, epoch: int, update: AttemptUpdate) -> None:
        fields = update.fields()
        if not fields:
            return
        cols = ", ".join(f"{k} = ?" for k in fields)
        self.conn.execute(
            f"UPDATE attempts SET {cols} WHERE run_id = ? AND epoch = ?",
            (*fields.values(), run, epoch),
        )

    def apply(
        self,
        run: RunId,
        epoch: int,
        event: BoxEvent,
        update: AttemptUpdate | None = None,
    ) -> tuple[AttemptRecord, tuple[Effect, ...]]:
        row = self._one("SELECT * FROM attempts WHERE run_id = ? AND epoch = ?", (run, epoch))
        if row is None:
            raise InvalidInput(f"no attempt {epoch} for run {run}")
        before = _attempt(row)
        after, effects = transition(before.state, event)
        if (
            update is not None
            and not before.terminal
            and (
                after.phase is not before.phase
                or before.phase not in (BoxPhase.CLOSING, BoxPhase.CLOSE_UNCONFIRMED)
            )
        ):
            self.update_attempt(run, epoch, update)
        self.conn.execute(
            "UPDATE attempts SET phase = ?, chain = ?, provider_obs = ?, cancel = ? "
            "WHERE run_id = ? AND epoch = ?",
            (
                after.phase.value,
                after.chain.value,
                after.provider.value,
                int(after.cancel),
                run,
                epoch,
            ),
        )
        fresh = self._one("SELECT * FROM attempts WHERE run_id = ? AND epoch = ?", (run, epoch))
        assert fresh is not None
        return _attempt(fresh), effects

    def request_cancel(self, run: RunId, info: CancelInfo) -> None:
        self.conn.execute(
            "UPDATE runs SET cancel = COALESCE(cancel, ?) WHERE run_id = ?",
            (json.dumps(info.to_dict(), sort_keys=True), run),
        )

    def end_run(self, run: RunId, at: float, note: str) -> bool:
        record = self.run(run)
        if record is None or record.ended is not None:
            return False
        if not record.all_terminal:
            raise InvalidInput(
                f"run {run} still has a deployment that is not verified closed; "
                "it cannot be forgotten"
            )
        self.conn.execute(
            "UPDATE runs SET ended = ?, note = CASE WHEN note = '' THEN ? ELSE note END "
            "WHERE run_id = ?",
            (at, note, run),
        )
        return True

    def set_note(self, run: RunId, note: str) -> None:
        self.conn.execute("UPDATE runs SET note = ? WHERE run_id = ?", (note, run))

    def append_ledger(self, row: LedgerRow, at: float) -> bool:
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO ledger (at, run_id, epoch, row) VALUES (?, ?, ?, ?)",
            (at, row.run, row.epoch, json.dumps(row.data, sort_keys=True)),
        )
        return cur.rowcount == 1

    def record_job(self, job: JobRecord) -> JobRecord:
        self.conn.execute(
            "INSERT INTO jobs (run_id, name, cmd_sha256, idempotency_key, submitted, phase, "
            "exit_code) VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (run_id, name) DO NOTHING",
            (
                job.run,
                job.name,
                job.cmd_sha256,
                job.idempotency_key,
                job.submitted,
                job.phase.value,
                job.exit_code,
            ),
        )
        for existing in self.jobs(job.run):
            if existing.name == job.name:
                return existing
        return job

    def set_job_phase(self, run: RunId, name: str, phase: JobPhase, exit_code: int | None) -> None:
        self.conn.execute(
            "UPDATE jobs SET phase = ?, exit_code = ? WHERE run_id = ? AND name = ?",
            (phase.value, exit_code, run, name),
        )


class ReadStore(_Reader):
    def __init__(self, root: Path) -> None:
        self.root = root
        self.path = root / DB_NAME
        if not self.path.exists():
            raise CorruptState(f"no barge state database at {self.path}", [REPAIR])
        self.conn = _connect(self.path, readonly=True)

    def close(self) -> None:
        self.conn.close()


class WriteStore:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.path = root / DB_NAME

    @contextmanager
    def write_tx(self) -> Iterator[WriteTx]:
        if in_write_tx():
            raise ReentrantWrite(
                "a barge write transaction is already open on this thread; pass the "
                "WriteTx down instead of opening another"
            )
        conn = _connect(self.path, readonly=False)
        _local.depth = 1
        try:
            try:
                conn.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                if _is_busy(exc):
                    raise InvalidInput(BUSY_MESSAGE) from None
                raise
            tx = WriteTx(conn)
            try:
                yield tx
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
        finally:
            _local.depth = 0
            conn.close()

    def reader(self) -> ReadStore:
        return ReadStore(self.root)


def create_schema(path: Path) -> None:
    conn = _connect(path, readonly=False)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(DDL)
        conn.execute(
            "INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        found = conn.execute("PRAGMA quick_check").fetchone()
        if not found or found[0] != "ok":
            raise CorruptState(f"the barge state database {path} failed its check", [REPAIR])
        version = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        if version is None or int(version[0]) > SCHEMA_VERSION:
            raise CorruptState(
                f"the barge state database {path} was written by a newer barge; run `barge update`",
                ["barge update"],
            )
    except sqlite3.DatabaseError as exc:
        if _is_busy(exc):
            raise InvalidInput(BUSY_MESSAGE) from None
        raise CorruptState(
            f"the barge state database {path} is damaged ({exc})", [REPAIR]
        ) from None
    finally:
        conn.close()
    os.chmod(path, 0o600)
