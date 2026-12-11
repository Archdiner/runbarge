# Changelog

All notable changes to `runbarge` (`barge`) are documented in this file.

## 0.2.1

### Features

- **`barge inventory` (CLI and MCP):** Read-only command that inspects Akash GPU pricing and online provider capacity (`gpus`, `cpu`, `mem_gi`, `disk_gi`, `persist_gi`) without creating a deployment.
- **`barge logs --follow`:** Streams remote job output until the job finishes.
- **Cached post-teardown logs and `--keep-on-fail`:** `barge wait --down` and `barge run` now cache full job logs (and boot-time `--setup` failure logs) to `~/.local/share/barge/logs/<box>-<job>.log` before closing the deployment, embed a head+tail preview and `log_path` on `JobFailed`, and let `barge logs NAME JOB` read the cached log after teardown. Pass `--keep-on-fail` to `wait` or `run` to keep a box open on job failure.
- **`--preset pytorch-devel` and updated `pytorch` preset:** Added `pytorch-devel` (`pytorch/pytorch:2.5.1-cuda12.4-cudnn9-devel` with `gcc` and `nvcc` for Triton and C extensions) and updated `pytorch` to `2.5.1-cuda12.4-cudnn9-runtime`.

### Fixes & Reliability

- **Upload-before-setup lifecycle (`BOX_SETUP_DEFER=1`):** When `barge run` combines `--put` with `--setup`, Python images wait for all `--put` uploads before running `--setup`, while Python-less images still run bootstrap setup in the container boot script.
- **VRAM and capacity `no_offer` diagnosis:** Split VRAM-qualified GPU requests (such as `a100:40Gi`) when diagnosing `no_offer`, surface untagged (`ram_gi=null`) and alternate-VRAM supply, and report the largest free `(gpus, cpu, mem, disk, persist)` provider slot in one call.
- **Stale `create_unknown` reconciliation:** `barge gc` and `barge doctor` now sweep all non-terminal attempts on dead runs, separate stale dead `create_unknown` and `intent` rows from live boxes, and prune them cleanly on `barge gc --yes`.
- **Thin-market early bid settling:** `barge up` leases once at least one usable bid has settled for 25 seconds after 30 seconds elapsed, instead of waiting the full 90 seconds on thin markets.
- **CLI and platform polish:** Echo a single-line `barge: <outcome>: <message>` summary to stderr on non-zero `--json` exits while keeping stdout a single JSON document; align receipt `ours` and `ours_unconfirmed` counts with `barge canary`; show `--json` in every subcommand `--help`; remove the doubled `"job job failed"` wording; handle headless keyring errors cleanly; and fail fast on unsupported native Windows with a clear WSL/POSIX message.

## 0.2.0

### Breaking Changes

- **Fixed, non-colliding CLI exit codes (`0` through `15`, plus `128 + sig`):**
  In 0.1.x, `wait` and `run` returned raw remote process exit codes directly,
  which collided with barge's own error codes. Starting in `0.2.0`, every
  outcome kind maps to a dedicated CLI exit code, and OS signal termination
  exits `128 + signum` (`130` for `SIGINT`, `143` for `SIGTERM`):

  | Exit | Outcome | Meaning |
  |---|---|---|
  | `0` | `ok` | Command succeeded |
  | `1` | `job_failed` | Remote job exited non-zero (raw remote exit code is reported in `job_exit` and the error message) |
  | `2` | `invalid_input` | Bad CLI flags, arguments, config, or names |
  | `3` | `job_lost` | Job lost to container restart or closed deployment |
  | `4` | `box_unreachable` | Box stopped answering for `--unreachable-min` |
  | `5` | `close_unconfirmed` | Akash did not confirm deployment close; inspect `barge ls` and `barge gc --yes` |
  | `6` | `budget_exceeded` | Hard `--budget` or daily `budget_usd_per_day` cap reached |
  | `7` | `download_failed` | `get` or SHA-256 verification failed |
  | `8` | `partial_inventory` | `jobs`, `cost`, `ls`, `status`, or `doctor` saw partial results |
  | `9` | `corrupt_state` | Damaged `store.db` or `installation.id`; recover with `barge doctor --repair` |
  | `10` | `no_offer` | No acceptable bids under cap or filters |
  | `11` | `start_failed` | Boot, setup, or `/health` timed out |
  | `12` | `cancelled` | Cancelled by user or runtime deadline reached |
  | `13` | `akash_rejected` | Console API key or request rejected |
  | `14` | `not_found` | Box, job, or remote path does not exist |
  | `15` | `unexpected_spend` | New in `0.2.0`: `barge canary` detected unexpected or still-billing deployments |

- **Single-document `--json` contract:** Passing `--json` on any verb emits
  exactly one JSON document on stdout with `outcome`, `exit_code`, `message`,
  and `next`. All progress lines, logs, and update notices go to stderr.
- **Safe directory downloads:** `barge get` stages and SHA-256 verifies every
  file before committing: dedicated output folders are replaced atomically, `.`
  (`cwd`) merges verified files without touching sibling files, and `/`,
  `$HOME`, and parent ancestors of `cwd` are refused.

### Architecture & Reliability

- Rebuilt on a clean unidirectional package tree (`kernel`, `store`, `akash`,
  `remote`, `workflows`, `surfaces`) backed by a single SQLite WAL database
  (`store.db`) with an integrity-checked `installation.id` mirror and automatic
  migration from 0.1.x JSON state directories (preserving held starter locks
  and `ready_at` history).
- Fail-closed corrupt-state handling with `barge doctor --repair [--install-id]`,
  while distinguishing transient SQLite busy locks from database damage.
- Enforced strict Akash `runtimeLimitHours` integer limits, observed-closed
  verification (`404` is never treated as closed), `closed_but_active` cleanup
  in `barge gc --yes`, and daily budget enforcement across CLI, MCP, and SDK.
- Hardened the stdlib-only container agent (`barge/remote/agent.py`): per-upload
  `.barge-part.<upload_id>` staging, HTTP 409 rejection of stale chunks after
  commit, literal `%XX` filename handling, zombie `/proc` state detection,
  `--setup` rerun on container restarts with `--persist`, and strict `box_id` /
  `boot_id` job isolation.

### New Core Features

- `barge canary --json`: account-wide active deployment check (`ours == 0`,
  `active == 0`, `closed_but_active == []`).
- `barge files NAME [PATH] --json`: workspace listing with explicit `truncated`
  flag when entries exceed the listing cap.
- `barge init`: writes `~/.config/barge/config.toml` (mode `0600`) with spend
  safety defaults.
- GPU VRAM variant selection (`--gpu a100:80Gi`, `--gpu a100:40Gi`) and `ram_gi`
  visibility in `barge quote`.
- Curated image presets (`--preset vllm|pytorch|whisper`).
- Checked-in `FEATURE_MAP.json` and auto-derived `docs/statechart.mmd` verified
  in CI alongside Python BFS, TLA+ TLC models, Hypothesis stateful fuzzing,
  and an AST mutation testing gate.

### Experimental Features (Opt-In)

- Multi-epoch durable failover (`barge run --durable`, `--ckpt-dir`,
  `--max-epochs`), `$BARGE_CKPT` local and presigned S3/R2 checkpoint sync,
  headless `barge watch`, and HMAC webhooks (`--webhook`, `--webhook-secret`)
  are included behind an explicit opt-in (`BARGE_EXPERIMENTAL=1` or
  `--experimental`). When unset, these commands and flags are hidden from
  default help/docs and webhooks are completely inert (zero outbound HTTP calls
  and zero secret reads).
