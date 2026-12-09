# Contracts and invariants

What barge promises, how each promise is enforced, and what is still open.
Status: `enforced` means a test or CI gate fails if the behaviour regresses.

## Automation contract

| Rule | Status | Enforced by |
|---|---|---|
| Only `up` and `run` rent, and both require `--max-usd-hr` | enforced | parser tests, SKILL |
| Live tests are opt-in and capped | enforced | `test_live_contract.py`, nightly canary |
| `stdout` is one JSON document when `--json` is set | partial | `update --check`, `run`, `status`; `job`, `kill`, `gc` still mix text |
| Progress and warnings go to `stderr` with `[MM:SS]` | enforced for rent verbs | `_say`, quote bid progress |
| Exit 0 only when the requested action completed | partial | close failure and unreachable still collapse into 2 |
| A job's own exit code passes through; lost is 3 | enforced | `job_outcome`, `Job.wait` |
| A failed job names itself and its code | enforced | `test_wait_says_which_job_failed_and_with_what` |

## Ownership and lifecycle

| Invariant | Status | Enforced by |
|---|---|---|
| Intent is on disk before `POST /deployments` | enforced | `test_intent_is_on_disk_before_create_is_called` |
| Every deployment carries the run id where the Console cannot redact it | enforced live | placement tag, live tag replay, `test_sdl_carries_the_tag_in_the_placement_name` |
| A redacted tag is `barge:unknown`, reported and never auto-closed | enforced | `test_unknown_tag_is_reported_not_closed` |
| A deployment is closed only after it is observed `closed` | enforced | `_close_verified`, 404 is retried and reported |
| A 404 alone never frees a record or stops a live starter | enforced | `test_missing_is_not_closed`, `test_only_the_down_flag_stops_a_starter` |
| At most one live deployment per box name | enforced | name claim lock, `test_same_name_rents_once` |
| One writer per box record, closed and cancel are monotonic | enforced | `State.update`, `test_closed_survives_a_late_writer`, `test_concurrent_updates_never_raise` |
| A box closed while starting reports closed | enforced | `test_closed_starting_box_reports_closed` |
| A record left mid-start is freed by `down`, not by `ls` | enforced | recovery hint, inventory tests |
| Quote deployments are recoverable | enforced | quote uses `<installation>:<run>`, intent before POST |
| The canary leaves zero active deployments | enforced in nightly | `ci.yml` checks `active == 0` and `ours == 0` |

## Money and startup

| Invariant | Status | Enforced by |
|---|---|---|
| Worst case is `max_usd_hr x hours` for the whole command, across retries | enforced | one deadline shared by attempts |
| A cancelled start never leases or reports ready | partial | stop checks before and after lease; start-after-cancel test still missing |
| Every ended lease writes a ledger row before close is attempted | enforced | emit before `_close_verified` |
| A supplied budget is checked before each attempt | enforced | `BudgetError` before the next lease |
| Price conversion uses the chain's real block time | enforced | live `/blocks` calibration, measured 5.83 s |
| An image that never runs is not retried on other providers | enforced | boot verdict with no replicas |
| A start timeout is one deadline, not URI wait plus health wait | enforced | `lease_deadline` |

## Files and jobs

| Invariant | Status | Enforced by |
|---|---|---|
| Uploads and downloads are atomic per file, checksummed | enforced | `.barge-part`, `.part`, sha |
| A commit without a sha is rejected | enforced | `sha required` |
| The box root cannot be written or removed | enforced | root path guard |
| A job name cannot escape the jobs directory | enforced | name validation on run and job |
| A repeated `POST /run` does not execute twice | enforced | idempotent run lock, `already finished` response |
| A live job survives an agent-only restart without a duplicate | enforced | pid evidence, resume adoption |
| A persisted volume does not resume another box's job | enforced | box id in job meta |
| Directory get never writes outside its destination | partial | containment check pending |
| `ls` never silently truncates | partial | still caps; needs an explicit error |

## Readiness scorecard

`scripts/readiness.py` measures any checkout. Release profile checks import,
tests, and lint. Parity profile adds no suppressions, one package tree, and
zero commits behind master.

```bash
python scripts/readiness.py /path/to/checkout --profile parity
```

## Still open

| Gap | Risk | Next |
|---|---|---|
| CLI JSON purity on `job`, `kill`, `gc` | agents cannot parse reliably | one document per verb, contract tests |
| Exit codes 3/4 collide with job codes | wrong retry decisions | carry `outcome` in JSON; document ambiguity |
| `down` after a verified close can exit 2 when listing active fails | false failure | treat refresh errors as warnings |
| `ls` truncation and directory get atomicity | partial outputs | explicit truncation error, staged dir rename |
| `.barge-part` sharing between concurrent uploads | lost bytes | per-upload part names |
| installation id can be rebound if the file is corrupt | prior boxes look foreign | write-once id, typed error |
| ledger rows for crash-close and double down | under/overcounted spend | idempotent per run id |
| no CLI contract test suite | regressions reach agents | `tests/test_cli_contract.py` |
| GPU memory variant is invisible | 40 vs 80 GB surprise | `ram_gi` on offers, `gpu:80Gi` parsing |
| mutation score is not gated | blind spots return | mutmut in nightly once it runs clean |
