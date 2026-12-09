# Guarantees

Akash is not reliable. Barge is. These are the contracts, where each one
lives, and how it is tested.

| # | Contract | Code | Test |
|---|---|---|---|
| G1 | No orphan billing. Every deployment Barge creates is eventually closed, even if the client dies. | `State.write_intent` before `create` and `quote`; pid, process start and a held lock; `BARGE_RUN_ID=<installation>:<run>`; `_close_verified`; `Box.reconcile` closes a dead run after `orphan_grace_s` | crash/grace/lock tests, 200-seed simulation, TLC `EventuallyClosed` |
| G2 | Never touches a deployment it did not create, including another Barge installation on the same account. | `OwnedDeployment` only; cleanup filters by installation ID and reports others | foreign-install test, 200-seed simulation |
| G3 | Money caps hold. No bid above `max_usd_hr`, no denied provider, no worst case over budget. | `core.decisions.choose_offer`, `budget_allows`, `BoxSpec.validate` | `test_g3_offer_choice_never_denied_or_over_cap` |
| G4 | Never lies. Success only on an observed exit 0; every other ending is typed. | `core.decisions.job_outcome`, `JobOutcome`, `Job.outcome` | `test_g4_success_only_on_exit_zero`, real-server non-zero/lost tests |
| G5 | Outputs are exact or absent. | Agent `.barge-part` + `/commit`; client `.part` + rename after sha256 | chunk reorder/drop/dup tests, bad commit test |
| G6 | Progress when a usable offer exists and a provider stays up. | `AkashBackend.create` retries, start deadline, `--resume` | live CPU and GPU smoke, real-server resume and 503 retry tests |
| G7 | A repeated command never rents a second box. | State keyed by name; `Box.open` returns the existing box; intent before create | `test_g7_open_is_idempotent`, 200-seed simulation |
| G8 | `down` closes a box in every phase, and a stopped start rents nothing else. | `Box.stop_starting` closes from the local record; `create` checks `should_stop` in every wait loop | `test_starting.py`, `test_akash_create.py` stop test |
| G9 | An image failure is reported as one, never retried on another provider and never counted against a provider. | `boot_script`, `boot_verdict`, `BootFailed`, `AttemptFailed.cause`, `provider_history` | `test_boot.py` (real `sh`), `test_akash_create.py`, `test_ranking.py` |
| G10 | Every lease that ended is in the ledger with its cost, including starts that never got ready. | `AttemptFailed` event, `Box._ledger`, `spend_summary` | `test_starting.py`, `test_cost.py` |

## How G1 works

```
write intent(run_id) ──► POST /deployments (SDL: BARGE_RUN_ID=<install>:<run>)
        │                                   │
        │ crash here                         │ crash here
        ▼                                   ▼
  intent remains                     deployment is tagged
        └──── reconcile: own install, lock free, 10 min grace passed? close and verify ────┘

other installation's tag: report only, never close.
```

The intent holds `pid`, `proc_start` and a held `flock`. If the process dies,
the lock is released. A run that never reached `open` is closed after
`orphan_grace_s` (default 600). The `--hours` runtime limit remains the
backstop when no client survives to reconcile. `gc` without `--yes` is
read-only: it reports orphans, foreign tags and stale boxes but closes none.

## Installation scoping

`~/.local/share/barge/installation.json` holds a random installation ID. The
tag is `<installation>:<run>`. Cleanup only closes tags with the local
installation ID whose intent deadline has passed. Other installations' tags
are reported by `gc` and left alone. Two machines can share one Akash key.

## How G5 works

```
upload:  PUT /f/x?offset=N  ──► /w/x.barge-part
         POST /commit {path:x, sha} ──► verify sha, rename to /w/x
download: GET ranges ──► local.part ──► verify sha ──► rename to local
```

A partial upload is invisible as `x`; a partial download never appears as
`local`.

## Simulator

`scripts/simulate.py --seeds 100000` runs the ownership lifecycle with seeded
faults: crash after create, close failure, foreign installations. It asserts
that no owned deployment stays active and that other installations' deployments
are untouched.

## TLC

`spec/Barge.tla` models create, a lost local record, reconcile, and the
runtime limit. `EventuallyClosed` is checked as a temporal property with weak
fairness only on the runtime limit. Local result: 361 distinct states, no error. The deliberately broken variant `spec/BargeBroken.tla` drops the runtime limit and TLC reports the temporal violation, so the property is not vacuous.
CI runs TLC on every push.

## What is not proven yet

- 100,000-seed nightly, mutation testing and the live canary are wired in
  `.github/workflows/ci.yml` but not observed running here.
- OpenAPI drift is a script (`scripts/openapi_check.py`), not a scheduled job
  yet.
- `barge replay` and trace capture are not implemented.
- `--resume` is at-least-once: a container restart between process exit and
  the exit file write can run the job twice. Jobs must be idempotent.
- TLC covers ownership and liveness, not jobs or money arithmetic.

## Live evidence

| Date | What | Result |
|---|---|---|
| 2026-12-08 | CPU box, put/sh/job/wait/get/down | passed, ~$0.0002 |
| 2026-12-08 | A100-SXM4-40GB, torch CUDA | passed, $0.0209 |
| 2026-12-08 | live contract: command reached the container | passed, ~$0.001 |
| 2026-12-08 | demo on trial V100 | passed, 2m25, $0.0076 |
| 2026-12-08 | demo after deploy-time tracking | `starting` in `ls`, trial credit, $0.0080 |

## Mutation testing

An earlier `mutmut run` on `src/barge/core/decisions.py` killed 51 of 67
mutants (76%). Spot-checking three survivors found two missing assertions: the
exact `max_usd_hr + 1e-9` offer boundary and the lost-job reason. Both now have
tests. The third survivor only dropped a reason string, which is equivalent for
callers that check `kind`. Re-run with `mutmut run`; the configuration is in
`pyproject.toml`. A later local re-run reported `segfault` for every mutant in
both the 3.14 and 3.12 venvs, so treat the score as historical until it runs
clean again.

## Development invariants

These stop the same bug from coming back. Each row is a test or a CI gate.

| Invariant | Enforced by |
|---|---|
| Version matches between `pyproject.toml` and the package | `tests/test_invariants.py` |
| Project URLs point at `Archdiner/runbarge`, never the old name | same |
| Docs never put a job on port 8000, which the box agent owns | same |
| User-facing text has no em dashes | same |
| Every GPU SDL has a vendor and at least one model | same, plus golden files in `tests/golden/` |
| `barge jobs` works without a box name | same |
| `quote` writes an intent and closes it, even on failure | `QuoteIntentTest` |
| `gc` without `--yes` closes nothing | `test_g1_dry_run_does_not_close_orphan` |
| A start that never finishes is closed and dropped after the grace period | `test_g1_crash_after_create_leaves_no_orphan` |
| A missing key is never reported as a dead network | `DoctorTest` |
| `barge update` works when the environment has no pip | `UpdateTest` |
| The update check is cached, optional, and never changes doctor's exit code | `VersionCheckTest`, `DoctorTest` |
| At most one update notice per session, on stderr only | `SessionNoticeTest` |
| The wheel contains the box agent and the `barge` entry point | `ci.yml` `package` job |
| A release tag matches the version | `publish.yml` |
