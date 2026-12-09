# Audit inventory for the 0.2 architecture

Every bug and Akash quirk the five audits and the field log (`INCIDENTS.md`)
found, and the structure in 0.2 that makes it impossible to write again.
"Fixed by structure" means a type, a table, a lint rule or a checked
invariant fails when the bug comes back. A code review alone does not count.

## Akash Console API quirks

| Quirk | Where it bites | 0.2 structure |
|---|---|---|
| SDL env values come back redacted (`ac-secret://s0_e2`) | ownership tag unreadable, orphan never matched | run id also in the placement name `dcloud-<installation>-<run>`; `kernel/tags.py` reads env first, then placement; redacted with no placement is `barge:unknown` and is never closed |
| `GET /deployments/{dseq}` can 404 for a live deployment while the Console catches up | 404 read as "closed" frees a billing record | `kernel/state.py`: 404 is `ChainObs.MISSING`, which changes no phase; only `state == "closed"` or absence from the paginated active list is `ClosedVerified` |
| `POST /deployments` can time out after the deployment exists | intent closed, deployment billed until its runtime limit | attempt stays `CreateUnknown`; reconcile closes it by tag; `MutatingOp` is never retried |
| `DELETE` returns before the chain closes | "closed" with no proof | close is a `MutatingOp` followed by `IdempotentOp` polls; `CloseUnconfirmed` counts at worst case until verified |
| Blocks are about 5.8 s, not 7.5 s | price ceiling and cost off by 25% | `akash/clock.py` calibrates from `/blocks`; the lint bans block-time literals elsewhere |
| `/leases` can error after the lease exists | a real lease is abandoned | lease errors lead to a deployment GET, never to an assumption |
| Provider ingress answers 404 or 503 while a box is healthy behind it | job reported lost, box reported closed | provider evidence (`Reachable`, `Http404`, `Timeout`) is separate from chain evidence |
| Ingress bodies cap near 1 MB | large uploads fail | chunked uploads into a per-upload part file |
| The SDL and env token are visible to the provider | secrets leak | no secret in an SDL; the box token is per box and only gates the agent |

## Bugs found by the audits

| # | Bug | Money or trust impact | 0.2 structure |
|---|---|---|---|
| A1 | `Box.open` held a name `flock` while helpers took it again | `up` hung forever (H1) | one SQLite `BEGIN IMMEDIATE` per `write_tx`; helpers take `WriteTx` and cannot lock; re-entry raises at once |
| A2 | Provider or Console 404 closed the local record | box still billed, name freed, second box rented (H2) | evidence-separated reducer; `Closed` only on `ChainClosed` |
| A3 | three 404s after `DELETE` treated as closed | unverified close reported as success | `CloseUnconfirmed` outcome, exit code 5 |
| A4 | POST timeout closed the intent | orphan billed to its runtime limit | `CreateUnknown` phase; tag reconcile |
| A5 | `--budget` had to be at least `max_usd_hr x hours` | `--budget` was not a cap | runtime limit is `min(hours, remaining budget / max_usd_hr)`; runtime check closes at the cap |
| A6 | failed attempts missing from the receipt | receipt under-reported spend | `kernel.accounting.worst_case_spend` used by both the cap and the receipt |
| A7 | per-call retries with their own sleeps | retries outlived `--hours` | one `ExecutionBudget` deadline threaded through every call |
| A8 | uploads to one path shared one `.barge-part` | concurrent writers corrupted each other | `.barge-part.<upload_id>`; one commit lock per path |
| A9 | `/ls` stopped at 5000 entries without saying so | directory `get` silently partial (G5) | `{entries, total, truncated}`; `get` refuses a truncated listing |
| A10 | directory `get` wrote files in place one by one | a failure left a half directory | sibling `.barge-get.<run_id>` staging, sha256 and containment checks, atomic swap |
| A11 | remote paths with `..` could write outside the local destination | file overwrite on the client | `ContainedLocalPath` parsed at the edge |
| A12 | `kill` wrote `-15` even if the job had already exited | real exit code replaced | `kill` never writes an exit; a killed job's exit comes from the wrapper |
| A13 | agent restart could relaunch a live job, or call it lost | duplicate side effects or false `JobLost` | persisted `pid`, `pid_start`, `boot_id`; relaunch only on a new boot with no exit |
| A14 | `barge files` was suggested in errors but did not exist | dead-end advice | `COMMAND_REGISTRY`; lint rule 7 checks every `barge <verb>` string |
| A15 | `barge jobs` skipped unreachable boxes and said "no open boxes" | false "nothing running" | `PartialInventory` with a nonzero exit |
| A16 | `--json` mixed logs and JSON on stdout (`job`, `kill`, notices) | agents failed to parse | `surfaces/cli/io.py` is the only writer; one JSON document per command |
| A17 | corrupt `installation.json` minted a new id silently | every own box became "another install", never cleaned up | sha256-tagged id, fail closed, `barge doctor --repair` |
| A18 | `ls` wrote records while reading | a read could change ownership state | read workflows get `ReadStore` only; lint rule 3 |
| A19 | canary counted only local records | an untracked live deployment passed the check | canary lists every active deployment on the account |
| A20 | `up` on a name another process was starting printed "already open" with no URL | caller used a box that was not ready | `up` returns `Ok` only after `/health` answers with a `boot_id` |
| A21 | `down` did not say who cancelled (incident 18) | agent blamed barge | `cancel` records pid, host and time; the starter prints them |
| A22 | SIGTERM and SIGINT exits were not distinct | callers could not tell a signal from a failure | `128 + signal` from `surfaces/cli/io.py` |

## Field incidents still open in 0.1.8

| # | 0.2 answer |
|---|---|
| 11 block time | calibrated; open until a live receipt is within 5% of `/deployment-spend` |
| 17 GPU memory, model strings, quote progress | quote prints progress on stderr; unchanged items stay listed in `INCIDENTS.md` |
| 18 who stopped the box | A21 |
