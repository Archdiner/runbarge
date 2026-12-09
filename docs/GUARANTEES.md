# Guarantees

Akash is not reliable. Barge is. These are the runtime contracts enforced in
`runbarge 0.2.0`, where each one lives, and how it is verified.

| # | Contract | Code | Verification |
|---|---|---|---|
| G1 | No orphan billing. Every deployment Barge creates is eventually closed, even if the client dies. | `store/db.py` WAL row before `POST /deployments`; `store/liveness.py` flock; `BARGE_RUN_ID=<installation>:<run>`; `workflows/write/lifecycle.py` `close_verified`; `workflows/write/fleet.py` `reconcile` after `orphan_grace_s` | `test_lifecycle.py`, `test_store.py`, 2,000-seed `simulate.py`, TLC `EventuallyClosed` |
| G2 | Never touches a deployment it did not create, including another Barge installation on the same account. | `kernel/tags.py` installation scoping; `reconcile` and `gc` filter by `Owner.THIS_INSTALL` and only report foreign tags | `test_parity.py`, `test_lifecycle.py`, `simulate.py` |
| G3 | Money caps hold. No bid above `max_usd_hr`, no denied provider, no worst case over `--budget` or `budget_usd_per_day`. | `kernel/decisions.py` `choose_offer`, `kernel/accounting.py` `worst_case_spend`, `kernel/spec.py`, `workflows/write/up.py` | `test_kernel.py`, `test_ranking.py`, `test_redteam_lifecycle.py` |
| G4 | Never lies. Success only on an observed exit 0; every other ending is typed with a fixed, non-colliding exit code (`0..15`, plus `128 + sig`). | `kernel/outcome.py`, `workflows/write/jobs.py`, `remote/agent.py` wrapper exit file | `test_agent.py`, `test_cli_contract.py`, `test_formal.py` |
| G5 | Outputs are exact or absent. | `remote/agent.py` `.barge-part.<upload_id>` + `/commit` SHA-256 check; `remote/staging.py` `.part` + `staged_dir` / `staged_merge_into_cwd` | `test_agent.py`, `test_fuzzer.py`, `test_redteam_remote.py` |
| G6 | Progress when a usable offer exists and a provider stays up. | `workflows/write/up.py` retries, registry-sized start deadlines, `--resume`, `remote/client.py` transient retries | Live CPU + A100 replays, `test_agent.py`, `test_lifecycle.py` |
| G7 | A repeated command never rents a second box. | SQLite unique live box name; `up` returns the existing box; `exec` deduplicates by job name | `test_lifecycle.py`, `test_fuzzer.py`, `simulate.py` |
| G8 | `down` closes a box in every phase, and a stopped start rents nothing else. | `workflows/write/down.py` marks cancel in SQLite; `Starter.stop_check` checks cancel in every wait loop | `test_lifecycle.py`, `test_redteam_lifecycle.py` |
| G9 | An image failure is reported as one, never retried on another provider and never counted against a provider. | `kernel/sdl.py` `boot_script`, `workflows/write/up.py` `agent_grace_s`, `kernel/decisions.py` provider history | `test_boot.py` (real `sh`), `test_ranking.py`, `test_lifecycle.py` |
| G10 | Every lease that ended is in the ledger with its cost, including starts that never got ready. | `store/db.py` attempt ledger rows, `workflows/read/boxes.py` `cost` and `receipt` | `test_store.py`, `test_cli_contract.py`, `test_parity.py` |

## How G1 works

```text
write SQLite WAL row + flock ──► POST /deployments (SDL: BARGE_RUN_ID=<install>:<run>)
        │                                     │
        │ crash here                          │ crash here
        ▼                                     ▼
  live row remains                      deployment is tagged on Akash
        └──── reconcile / gc --yes: own install, lock free, grace passed? close & verify ────┘

other installation's tag: report only, never close.
```

Each live run holds an OS file lock under `~/.local/share/barge/locks/`. If the
owning process dies, the lock is released. An unleased or crashed run is closed
and verified by `barge gc --yes` (and reconciled before new starts) after
`orphan_grace_s` (default 600 s). The integer `runtimeLimitHours` ceiling on
Akash remains the hard backstop even if no local client ever runs again. `gc`
without `--yes` is read-only.

## Installation scoping and fail-closed state

`~/.local/share/barge/store.db` (SQLite WAL) and `~/.local/share/barge/installation.id`
store the installation ID (`<installation>:<run>`). Cleanup only closes tags
belonging to the local installation. If `store.db` or `installation.id` is
damaged, Barge fails closed with exit code `9` (`corrupt_state`) instead of
generating a new ID that would orphan active boxes. Recover with
`barge doctor --repair --json`.

## How G5 works

```text
upload:   PUT /f/<path>?offset=N&upload_id=U  ──► /w/<path>.barge-part.<U>
          POST /commit {path, sha, upload_id} ──► verify sha256, atomic rename to /w/<path>
download: GET byte ranges ──► local .part / staged dir ──► verify sha256 ──► atomic commit
```

A partial upload is invisible at the target path; a stale chunk after commit is
rejected with HTTP 409; a partial directory download rolls back cleanly on any
error.

## Formal models, fuzzing, and mutation testing

- **Statechart + Python BFS:** `docs/statechart.mmd` is generated directly from
  `src/barge/kernel/state.py` (`scripts/statechart.py --check`). `tests/test_formal.py`
  runs an exhaustive BFS over the real reducer proving G1-G4, G7, terminal
  `CLOSED`, `NoOrphanSpend`, `BudgetCapRespected`, and non-bouncing
  `CLOSE_UNCONFIRMED`.
- **TLC (TLA+):** `spec/Barge.tla` checks `EventuallyClosed` with weak fairness
  only on the runtime limit (`spec/BargeBroken.tla` must fail). `spec/BargeG11.tla`
  checks multi-epoch checkpoint fencing and `NoSplitBrain` (`spec/BargeG11Broken.tla`
  must fail). CI runs TLC on every push.
- **Simulators & Hypothesis fuzzer:** `scripts/simulate.py --seeds 2000`,
  `scripts/simulate_g11.py --seeds 5000`, and `tests/test_fuzzer.py`
  (`RuleBasedStateMachine` over real SQLite WAL + real HTTP `agent.py`).
- **AST mutation gate:** `scripts/mutate.py` runs automated AST mutations across
  `barge/kernel/` and `barge/store/` (threshold >= 90%; 96%+ killed in `verify.sh`).

## Live Akash evidence (0.2.0)

| Date | What | Result |
|---|---|---|
| 2026-12-09 | Live CPU contract (`BARGE_LIVE=1 pytest tests/test_live_contract.py`) | passed, `$0.000005`, `closed_verified=true`, `ours=0` |
| 2026-12-09 | Live NVIDIA A100 replay (`dseq 1796799298376`, `$0.6064/h`) | passed, `$0.003954`, `closed_verified=true`, `ours=0` |
| 2026-12-09 | Live 2-provider G11 forced failover (`1796801122172 -> 1796801194436`) | passed, `$0.000178`, checkpoint restored, `ours=0` |
| 2026-12-09 | Live zero-context cold agent (`dseq 1796840304018`) | passed, `$0.001530` (1.37% receipt error), `active=0` |
| 2026-12-09 | Isolated `runbarge-0.2.0` wheel 3 MiB multi-chunk upload/SHA-256/`wait --get out/:.` (`dseq 1796847763383`) | passed, `$0.000008`, `closed_verified=true`, `active=0`, `ours=0` |

## Development invariants

Enforced automatically on every PR and release by `scripts/lint.py`,
`tests/test_invariants.py`, and `scripts/verify.sh`:

| Invariant | Enforced by |
|---|---|
| Unidirectional package architecture (`kernel -> store -> akash -> remote -> workflows -> surfaces`) | `scripts/lint.py` |
| Zero `# noqa`, `# type: ignore`, `# TODO`, `# HACK` suppressions and zero em dashes | `scripts/lint.py`, `tests/test_invariants.py` |
| `mypy --strict src/barge` across all modules | `ci.yml`, `scripts/verify.sh` |
| `agent.py` stays stdlib-only with zero S3/R2 credential references | `scripts/lint.py` |
| 100% key parity between `config.example.toml` and live config parser | `tests/test_invariants.py` |
| `FEATURE_MAP.json` matches CLI registry and MCP tool schemas | `scripts/feature_map.py --check` |
| `docs/statechart.mmd` matches `kernel/state.py` | `scripts/statechart.py --check` |
| Docs never put a user job on port 8000 (owned by box agent) | `tests/test_invariants.py` |
| Version matches `pyproject.toml`, `barge.__version__`, and release tag | `tests/test_invariants.py`, `publish.yml` |
| Wheel contains `barge/remote/agent.py` and installs cleanly in isolated venv | `ci.yml` `package` job, `scripts/verify.sh` |
