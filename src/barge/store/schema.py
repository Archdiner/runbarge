from __future__ import annotations

SCHEMA_VERSION = 1

DDL = """
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
  run_id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('box', 'quote')),
  spec TEXT NOT NULL,
  created REAL NOT NULL,
  deadline REAL NOT NULL,
  owner_pid INTEGER NOT NULL,
  owner_start TEXT NOT NULL,
  owner_host TEXT NOT NULL,
  cancel TEXT,
  ended REAL,
  note TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS one_live_box_per_name
  ON runs (name) WHERE ended IS NULL AND kind = 'box';
CREATE TABLE IF NOT EXISTS attempts (
  run_id TEXT NOT NULL REFERENCES runs (run_id),
  epoch INTEGER NOT NULL,
  phase TEXT NOT NULL,
  chain TEXT NOT NULL,
  provider_obs TEXT NOT NULL,
  cancel INTEGER NOT NULL DEFAULT 0,
  dseq TEXT,
  provider TEXT NOT NULL DEFAULT '',
  gpu TEXT NOT NULL DEFAULT '',
  uact REAL NOT NULL DEFAULT 0,
  created REAL NOT NULL,
  runtime_deadline REAL NOT NULL,
  leased_at REAL,
  ready_at REAL,
  closed_at REAL,
  url TEXT NOT NULL DEFAULT '',
  token TEXT NOT NULL DEFAULT '',
  boot_id TEXT NOT NULL DEFAULT '',
  restarts INTEGER NOT NULL DEFAULT 0,
  cause TEXT NOT NULL DEFAULT '',
  reason TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (run_id, epoch)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_attempt_per_dseq
  ON attempts (dseq) WHERE dseq IS NOT NULL;
CREATE TABLE IF NOT EXISTS jobs (
  run_id TEXT NOT NULL REFERENCES runs (run_id),
  name TEXT NOT NULL,
  cmd_sha256 TEXT NOT NULL,
  idempotency_key TEXT NOT NULL,
  submitted REAL NOT NULL,
  phase TEXT NOT NULL,
  exit_code INTEGER,
  PRIMARY KEY (run_id, name)
);
CREATE TABLE IF NOT EXISTS ledger (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  at REAL NOT NULL,
  run_id TEXT NOT NULL,
  epoch INTEGER NOT NULL,
  row TEXT NOT NULL,
  UNIQUE (run_id, epoch)
);
"""
