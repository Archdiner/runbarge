from __future__ import annotations

import fcntl
import json
import os
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..kernel.ids import (
    BoxName,
    Dseq,
    InstallId,
    RunId,
    install_id,
    parse_run_id,
    run_id,
    run_token,
)
from ..kernel.outcome import CorruptState, InvalidInput
from ..kernel.records import LedgerRow, Owner, RunRecord
from ..kernel.spec import BoxSpec
from ..kernel.state import BoxPhase, ChainObs
from .db import DB_NAME, ID_FILE, REPAIR, WriteStore, WriteTx, create_schema, id_tag
from .files import atomic_write, quarantine

LEGACY_ID = "installation.json"
LEGACY_DIRS = ("boxes", "intents")
LEGACY_LEDGER = "ledger.jsonl"
LEGACY_HOME = "legacy-0.1"


@dataclass(frozen=True)
class Opened:
    store: WriteStore
    installation: InstallId
    imported: dict[str, Any] = field(default_factory=dict)


def _read_mirror(root: Path) -> InstallId | None:
    path = root / ID_FILE
    if not path.exists():
        return None
    try:
        value, tag = path.read_text().split()
    except (OSError, ValueError):
        raise CorruptState(f"{path} is damaged", [REPAIR]) from None
    if id_tag(value) != tag:
        raise CorruptState(f"{path} fails its integrity check", [REPAIR])
    return install_id(value)


def _read_legacy_id(root: Path) -> InstallId | None:
    path = root / LEGACY_ID
    if not path.exists():
        return None
    try:
        return install_id(str(json.loads(path.read_text())["id"]))
    except (OSError, ValueError, KeyError, TypeError, InvalidInput):
        raise CorruptState(
            f"{path} is damaged; barge will not mint a new installation id over it",
            [REPAIR],
        ) from None


def _has_legacy_state(root: Path) -> bool:
    return (
        any((root / d).is_dir() and any((root / d).iterdir()) for d in LEGACY_DIRS)
        or (root / LEGACY_LEDGER).exists()
    )


def _write_identity(tx: WriteTx, root: Path, value: InstallId) -> None:
    tx.set_meta("installation_id", value)
    tx.set_meta("installation_tag", id_tag(value))
    atomic_write(root / ID_FILE, f"{value} {id_tag(value)}\n".encode())


def _provision(tx: WriteTx, root: Path) -> InstallId:
    mirror = _read_mirror(root)
    if tx.meta("installation_id") is not None:
        found = tx.installation()
        if mirror is not None and mirror != found:
            raise CorruptState(
                f"{root / ID_FILE} names installation {mirror} but the database says {found}",
                [REPAIR],
            )
        if mirror is None:
            _write_identity(tx, root, found)
        return found
    chosen = mirror or _read_legacy_id(root)
    if chosen is None:
        if _has_legacy_state(root):
            raise CorruptState(
                f"{root} has boxes from barge 0.1 but no installation id; barge will not "
                "mint a new one, because that would orphan them",
                [REPAIR],
            )
        chosen = install_id(secrets.token_hex(8))
    _write_identity(tx, root, chosen)
    return chosen


def open_store(root: Path) -> Opened:
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    create_schema(root / DB_NAME)
    store = WriteStore(root)
    imported: dict[str, Any] = {}
    with store.write_tx() as tx:
        installation = _provision(tx, root)
        if tx.meta("legacy_imported") is None:
            if _has_legacy_state(root) or (root / LEGACY_ID).exists():
                imported = _import_legacy(tx, root, installation)
            tx.set_meta("legacy_imported", "1")
    return Opened(store, installation, imported)


def _legacy_run(installation: InstallId, raw: Any) -> RunId:
    try:
        parsed = parse_run_id(str(raw))
    except InvalidInput:
        return run_id(installation, run_token(secrets.token_hex(8)))
    return parsed


def _disambiguate_box_name(tx: WriteTx, box: BoxName, rid: RunId) -> BoxName:
    stem = str(box).rstrip(".-_") or "box"
    for n in range(100):
        suffix = f"-{rid[-8:]}" if n == 0 else f"-{rid[-8:]}-{n}"
        trimmed = stem[: 63 - len(suffix)]
        candidate = BoxName(f"{trimmed}{suffix}")
        if tx.live_box(candidate) is None:
            return candidate
    return box


def _legacy_spec(data: dict[str, Any]) -> BoxSpec:
    spec = data.get("spec")
    raw: dict[str, Any] = spec if isinstance(spec, dict) else {}
    try:
        return BoxSpec.from_dict(raw)
    except (InvalidInput, TypeError):
        return BoxSpec(hours=float(data.get("hours") or 3.0))


def _legacy_phase(data: dict[str, Any]) -> BoxPhase:
    if data.get("url"):
        return BoxPhase.READY
    if data.get("dseq") and data.get("provider"):
        return BoxPhase.LEASED
    if data.get("dseq"):
        return BoxPhase.BIDDING
    return BoxPhase.CREATE_UNKNOWN


def _import_record(
    tx: WriteTx, installation: InstallId, data: dict[str, Any], kind: str, name: str
) -> None:
    rid = _legacy_run(installation, data.get("run_id"))
    if tx.run(rid) is not None:
        return
    created = float(data.get("created") or 0)
    spec = _legacy_spec(data)
    deadline = float(data.get("deadline") or created + spec.hours * 3600)
    try:
        box = BoxName(name) if kind == "quote" else BoxName(str(data.get("name") or name))
    except InvalidInput:
        box = BoxName(f"legacy-{rid[-8:]}")
    if kind == "box" and tx.live_box(box) is not None:
        box = _disambiguate_box_name(tx, box, rid)
    tx.create_run(
        RunRecord(
            run=rid,
            name=box,
            kind=kind,
            spec=spec,
            created=created,
            deadline=deadline,
            owner=Owner(int(data.get("pid") or 0), str(data.get("proc_start") or ""), ""),
            note="imported from barge 0.1",
        )
    )
    epoch = tx.add_attempt(rid, created, deadline)
    phase = _legacy_phase(data)
    which = str(data.get("dseq") or "")
    leased_raw = data.get("leased_at")
    leased_at = (
        float(leased_raw)
        if isinstance(leased_raw, (int, float)) and not isinstance(leased_raw, bool)
        else None
    )
    ready_at: float | None = None
    if phase is BoxPhase.READY:
        ready_after = data.get("ready_after_s")
        if (
            leased_at is not None
            and isinstance(ready_after, (int, float))
            and not isinstance(ready_after, bool)
        ):
            ready_at = leased_at + float(ready_after)
        else:
            ready_at = created
    tx.conn.execute(
        "UPDATE attempts SET phase = ?, chain = ?, dseq = ?, provider = ?, gpu = ?, uact = ?, "
        "leased_at = ?, ready_at = ?, url = ?, token = ?, boot_id = ?, restarts = ? "
        "WHERE run_id = ? AND epoch = ?",
        (
            phase.value,
            ChainObs.UNKNOWN.value,
            Dseq(which) if which else None,
            str(data.get("provider") or ""),
            str(data.get("gpu") or ""),
            float(data.get("uact") or 0),
            leased_at,
            ready_at,
            str(data.get("url") or ""),
            str(data.get("token") or ""),
            str(data.get("boot_id") or ""),
            int(data.get("restarts") or 0),
            rid,
            epoch,
        ),
    )


def _import_legacy(tx: WriteTx, root: Path, installation: InstallId) -> dict[str, Any]:
    home = root / LEGACY_HOME
    report: dict[str, Any] = {"runs": 0, "ledger_rows": 0, "corrupt": []}
    seen: set[str] = set()
    boxes = root / "boxes"
    for path in sorted(boxes.glob("*.json")) if boxes.is_dir() else []:
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            report["corrupt"].append(str(quarantine(path, home / "corrupt")))
            continue
        if not isinstance(data, dict) or data.get("closed"):
            continue
        _import_record(tx, installation, data, "box", path.stem)
        seen.add(str(data.get("run_id") or ""))
        report["runs"] += 1
    intents = root / "intents"
    for path in sorted(intents.glob("*.json")) if intents.is_dir() else []:
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            report["corrupt"].append(str(quarantine(path, home / "corrupt")))
            continue
        if not isinstance(data, dict) or data.get("closed") or str(data.get("run_id")) in seen:
            continue
        kind = "quote" if data.get("name") == "quote" else "box"
        _import_record(tx, installation, data, kind, str(data.get("name") or "quote"))
        report["runs"] += 1
    ledger = root / LEGACY_LEDGER
    if ledger.exists():
        for n, line in enumerate(ledger.read_text().splitlines()):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                legacy = RunId(f"legacy:{n}")
                if tx.append_ledger(LedgerRow(legacy, 0, row), float(row.get("closed") or 0)):
                    report["ledger_rows"] += 1
    for name in (*LEGACY_DIRS, LEGACY_LEDGER, LEGACY_ID):
        path = root / name
        if path.exists():
            quarantine(path, home)
    _quarantine_locks(root, home)
    report["moved_to"] = str(home)
    return report


def _lock_held(path: Path) -> bool:
    try:
        fd = os.open(path, os.O_RDWR)
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def _quarantine_locks(root: Path, home: Path) -> None:
    locks = root / "locks"
    if not locks.is_dir():
        return
    held = False
    for path in sorted(locks.iterdir()):
        if path.is_file() and _lock_held(path):
            held = True
            continue
        quarantine(path, home / "locks")
    if not held:
        try:
            locks.rmdir()
        except OSError:
            pass


def repair(root: Path, explicit: InstallId | None) -> dict[str, Any]:
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = root / DB_NAME
    report: dict[str, Any] = {"moved": [], "installation": None, "source": None}
    try:
        create_schema(path)
        store = WriteStore(root)
        with store.write_tx() as tx:
            current = tx.installation()
        if explicit is None or explicit == current:
            report["installation"] = current
            report["source"] = "database"
            try:
                mirror = _read_mirror(root)
            except CorruptState:
                mirror = None
            if mirror != current:
                with store.write_tx() as tx:
                    _write_identity(tx, root, current)
                report["source"] = "database, mirror rewritten"
            return report
    except CorruptState:
        pass
    try:
        mirror = _read_mirror(root)
    except CorruptState:
        mirror = None
    legacy = None
    try:
        legacy = _read_legacy_id(root)
    except CorruptState:
        legacy = None
    chosen = explicit or mirror or legacy
    if chosen is None:
        raise CorruptState(
            "no trustworthy installation id is left. Find it in the tag of one of your "
            "deployments (`barge canary` shows dcloud-<installation>-<run>) and run "
            "`barge doctor --repair --install-id <installation>`",
            ["barge canary", "barge doctor --repair --install-id <installation>"],
        )
    stamp = time.strftime("%Y%m%d-%H%M%S")
    for suffix in ("", "-wal", "-shm"):
        old = Path(str(path) + suffix)
        if old.exists():
            dest = old.with_name(old.name + f".corrupt-{stamp}")
            old.replace(dest)
            report["moved"].append(str(dest))
    mirror_path = root / ID_FILE
    if mirror_path.exists() and mirror != chosen:
        dest = mirror_path.with_name(mirror_path.name + f".corrupt-{stamp}")
        mirror_path.replace(dest)
        report["moved"].append(str(dest))
    create_schema(path)
    store = WriteStore(root)
    with store.write_tx() as tx:
        _write_identity(tx, root, chosen)
        if _has_legacy_state(root) or (root / LEGACY_ID).exists():
            _import_legacy(tx, root, chosen)
        tx.set_meta("legacy_imported", "1")
    report["installation"] = chosen
    report["source"] = "explicit" if explicit else ("mirror" if mirror else "barge 0.1 file")
    return report
