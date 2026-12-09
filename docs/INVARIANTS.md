# Contracts and invariants

What barge promises, how each promise is enforced in 0.2.0, and what is still
open. Status: `enforced` means a test, type, linter rule or CI gate fails if
the behaviour regresses.

## Automation contract

| Rule | Status | Enforced by |
|---|---|---|
| Only `up`, `run` and `demo` rent; `up` and `run` require `--max-usd-hr` | enforced | `COMMAND_REGISTRY`, `test_only_up_run_and_demo_rent_and_up_run_require_cap` |
| Live tests are opt-in and capped | enforced | `test_live_contract.py`, nightly canary |
| `stdout` is one JSON document when `--json` is set | enforced | `surfaces/cli/io.py` single writer, `test_json_output_is_single_valid_document_across_verbs` |
| Progress and notices go to `stderr` with `[MM:SS]` | enforced | `surfaces/cli/io.py`, `test_notice_goes_to_stderr_not_stdout_in_json_mode` |
| Every outcome kind has a distinct exit code; signals exit `128 + signum` | enforced | `EXIT_CODES`, `test_every_outcome_has_a_distinct_exit_code`, `test_signal_interruption_exits_with_128_plus_signum` |
| A failed job names itself and its code | enforced | `test_wait_says_which_job_failed_and_with_what` |
| Every `barge <verb>` reference names a real verb | enforced | `COMMAND_REGISTRY`, `scripts/lint.py` |

## Ownership and lifecycle

| Invariant | Status | Enforced by |
|---|---|---|
| Intent is on disk before `POST /deployments` | enforced | `test_intent_is_on_disk_before_create_is_called`, `scripts/simulate.py` |
| Every deployment carries the run id where the Console cannot redact it | enforced | placement tag, `test_sdl_carries_the_tag_in_the_placement_name` |
| A redacted tag is `barge:unknown`, reported and never auto-closed | enforced | `test_unknown_tag_is_reported_not_closed` |
| A deployment is closed only after it is observed `closed` | enforced | `close_verified`, `test_only_chain_closed_reaches_closed`, `test_close_stuck_returns_close_unconfirmed_and_canary_flags_it` |
| A 404 alone never frees a record or stops a live starter | enforced | `test_a_404_is_never_closed`, `test_provider_404_and_console_404_never_close_local_record`, `test_missing_is_not_closed` |
| At most one live deployment per box name | enforced | `WriteTx.create_run` unique claim, `test_name_claim_allows_at_most_one_live_box`, `test_same_name_rents_once` |
| One writer transaction per store, no re-entry, no network inside `write_tx` | enforced | `WriteStore.write_tx`, `GuardedTransport`, `test_reentrant_write_tx_raises_immediately`, `test_network_inside_write_tx_raises` |
| Closed and cancel are monotonic | enforced | `transition`, `WriteTx.request_cancel`, `test_closed_survives_a_late_writer`, `test_cancel_is_monotonic` |
| A box closed while starting reports closed | enforced | `test_closed_starting_box_reports_closed` |
| `ls` is strictly read-only and never frees records | enforced | `ReadEnv` / `ReadStore`, `scripts/lint.py` |
| Installation id is integrity-checked and fails closed on corruption | enforced | `store/open.py`, `test_corrupt_installation_id_fails_closed_and_repairs` |
| Quote deployments are recoverable | enforced | `fleet.quote` writes run + attempt before POST, `test_quote_shows_bids_and_closes_cleanly` |
| The canary checks every active deployment on the account | enforced | `boxes.canary`, `ci.yml` checks `active == 0` and `ours == 0` |

## Money and startup

| Invariant | Status | Enforced by |
|---|---|---|
| `runtimeLimitHours` sent to Akash is always a positive integer | enforced | `runtime_limit_hours`, `test_runtime_limit_hours_is_an_integer`, `FakeAkash` 400 guard |
| Worst case is bounded by `--hours` and `--budget` across all attempts | enforced | `runtime_hours_for_attempt`, `worst_case_spend`, `ExecutionBudget` |
| Unconfirmed closes count to the runtime limit until confirmed | enforced | `test_unconfirmed_close_is_billed_to_the_runtime_limit`, `test_close_timeout_stays_unconfirmed_even_when_cancelled` |
| A cancelled start never leases or reports ready and names who stopped it | enforced | `test_down_on_a_starting_box_closes_it_and_stops_the_starter` |
| Every ended lease writes an idempotent ledger row per `(run_id, epoch)` | enforced | `Effect.LEDGER_ROW`, `test_ledger_rows_are_idempotent_per_run_and_epoch` |
| Price conversion uses the chain's live block time | enforced | `akash/clock.py`, `scripts/lint.py` bans 7.5s literals |
| An image that never runs is not retried on other providers | enforced | `BootFailed`, `test_boot_failure_blames_image_and_does_not_retry` |
| `MutatingOp` (`POST /deployments`, `POST /leases`, `DELETE`) is never retried | enforced | `akash/ops.py` `once` vs `retry`, `test_post_ambiguous_recovers_by_placement_tag_without_retrying_post` |

## Files and jobs

| Invariant | Status | Enforced by |
|---|---|---|
| Uploads use per-upload `.barge-part.<upload_id>` and sha256 commit | enforced | `remote/agent.py`, `test_agent.py` |
| Downloads are staged per file/directory, checksummed and swapped atomically | enforced | `remote/staging.py`, `test_directory_get_is_atomic_and_refuses_truncation` |
| Directory `get` rejects `..` escapes, symlinks and truncated listings | enforced | `ContainedLocalPath`, `test_listing_reports_truncation`, `test_directory_get_is_atomic_and_refuses_truncation` |
| The box root cannot be written or removed | enforced | `test_box_root_cannot_be_written` |
| A job name cannot escape the jobs directory | enforced | `test_path_escape_is_blocked` |
| A repeated `POST /run` does not execute twice | enforced | `test_repeated_run_executes_once`, `test_same_name_with_another_command_is_refused` |
| A live job survives an agent-only restart without a duplicate | enforced | `remote/agent.py` pid/start/boot_id evidence |
| A persisted volume does not resume another box's job | enforced | `test_persisted_volume_does_not_resume_another_boxes_job` |
| Unreachable boxes in `jobs` return `PartialInventory`, never silent empty | enforced | `test_jobs_returns_partial_inventory_when_box_unreachable` |

## Still open

| Gap | Risk | Next |
|---|---|---|
| GPU memory variant is invisible before renting | 40 vs 80 GB surprise | `ram_gi` on offers, `gpu:80Gi` parsing |
| Live block-time receipt calibration check | drift vs `/deployment-spend` | live GPU replay against `/deployment-spend` |
| Mutation testing gate | blind spots return | wire `mutmut` in nightly once compatible with Python 3.12/3.14 |
