# Guarantees

Akash is not reliable. Barge is. These are the contracts, where each one
lives, and how it is tested.

| # | Contract | Code | Test |
|---|---|---|---|
| G1 | No orphan billing. Every deployment Barge creates is eventually closed, even if the client dies. | `State.write_intent` before `create`; `AkashBackend._close_verified`; `Box.reconcile`; `AkashBackend.reconcile` | `test_g1_crash_after_create_leaves_no_orphan`, `test_g1_close_failure_does_not_claim_closed`, 200-seed simulation |
| G2 | Never touches a deployment it did not create. | `OwnedDeployment` is the only type `Backend.close` accepts; `reconcile` only closes deployments carrying `BARGE_RUN_ID` | `test_g2_foreign_deployment_is_untouched` |
| G3 | Money caps hold. No bid above `max_usd_hr`, no denied provider, no worst case over budget. | `core.decisions.choose_offer`, `budget_allows`, `BoxSpec.validate` | `test_g3_offer_choice_never_denied_or_over_cap` |
| G4 | Never lies. Success only on an observed exit 0; every other ending is typed. | `core.decisions.job_outcome`, `JobOutcome`, `Job.outcome` | `test_g4_success_only_on_exit_zero` |
| G5 | Outputs are exact or absent. | Agent writes `.barge-part` and renames on `/commit`; client downloads to `.part` and renames after sha256 | `test_g5_download_is_exact_or_absent`, `test_g5_bad_commit_leaves_no_final_file` |
| G6 | Progress when a usable offer exists and a provider stays up. | `AkashBackend.create` retries, start deadline, `--resume` | live CPU and GPU smoke; fake backend resume test |
| G7 | A repeated command never rents a second box. | State keyed by name; `Box.open` returns the existing open box; intent is written before create | `test_g7_open_is_idempotent`, 200-seed simulation |

## How G1 works

```
write intent(run_id) ──► POST /deployments (SDL carries BARGE_RUN_ID) ──► lease ──► save open state
        │                                   │
        │ crash here                         │ crash here
        ▼                                   ▼
  intent remains                     deployment is tagged
        └──────────── reconcile: list active, find our tag, close, verify ────────┘
```

The runtime limit is the backstop when no client survives to reconcile.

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
faults: crash after create, close failure, foreign deployments. It asserts
that no owned deployment stays active and that foreign deployments are
untouched.

## What is not proven yet

- TLA+ model in `spec/Barge.tla` is written but TLC has not been run in CI.
- The 100,000-seed nightly and mutation testing are scripts/config, not a
  running pipeline.
- Contract tests against the live OpenAPI spec and `barge replay` are not
  implemented.
- `--resume` is at-least-once: a container restart between process exit and
  the exit file write can run the job twice. Jobs must be idempotent.

## Live evidence

| Date | What | Result |
|---|---|---|
| 2026-12-08 | CPU box, put/sh/job/wait/get/down | passed, ~$0.0002 |
| 2026-12-08 | A100-SXM4-40GB, torch CUDA | passed, $0.0209 |
