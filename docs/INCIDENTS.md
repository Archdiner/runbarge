# Field incidents

Every real problem an agent or a person hit while using barge, with what it
cost, the root cause, the fix, and the check that keeps it fixed. Add an entry
whenever a session goes wrong, even if nothing is fixed yet. An entry is
closed only when a test fails if the fix is reverted and, where money or
Akash behaviour is involved, a live replay passed.

Status: `fixed` (test and replay), `fixed, no replay` (test only), `open`.

| # | Seen | Symptom, as the agent saw it | Status |
|---|---|---|---|
| 1 | 2026-12 | `ls` listed the demo's own box as an untracked foreign deployment | fixed |
| 2 | 2026-12 | receipt said "trial GPU" and "cost $0.0086"; unclear who paid | fixed |
| 3 | 2026-12 | no serving recipe; `vllm serve` never exits, skill was batch-only | fixed, no replay |
| 4 | 2026-12 | no bids; agent probed shapes, caps and models by hand | fixed |
| 5 | 2026-12 | failover rejected a $0.49 bid under a $0.60 cap with no reason | fixed, no replay |
| 6 | 2026-12 | vLLM box never ready; blamed on image pull; three leases, about $0.65 | fixed, partial replay |
| 7 | 2026-12 | no output during a 20 minute start | fixed |
| 8 | 2026-12 | `down` refused a starting box; agent closed it by dseq itself | fixed |
| 9 | 2026-12 | killed start left a stale record; agent deleted the state file by hand | fixed, no replay |
| 10 | 2026-12 | agent added up spend by hand from estimates | fixed |
| 11 | 2026-12 | blocks are about 6 s, barge prices with 7.5 s | open |
| 12 | 2026-12 | `barge run -- "a && b"` ran the whole string as one program | fixed |
| 13 | 2026-12 | no-offer advice suggested a smaller, cheaper GPU than asked for | fixed, no replay |
| 14 | 2026-12 | image whose only python is in a venv off PATH could not boot | fixed |
| 15 | 2026-12-09 | own box shown as "another barge install"; tags unreadable | fixed |
| 16 | 2026-12-09 | `status` on a box closed while starting says "still starting" | fixed |
| 17 | 2026-12-09 | fresh-agent friction list; six items fixed, rest open | open |
| 18 | 2026-12-09 | booting box stopped by a `down` from another agent; message did not say who | open |
| 19 | 2026-12-09 | test runs leave box agent processes listening after a failure | fixed, no replay |

## 1. Own box listed as foreign

- Symptom: during `barge demo`, `barge ls` showed the demo's dseq under
  "untracked active deployments (not touched by gc)". An agent following the
  never-close-foreign rule sees its own billing box as someone else's.
- Root cause: the box record was written when the box became ready, not when
  the deployment was created.
- Fix: record at deploy time (1542491); `ls` labels owners from local records
  and SDL tags (b0eb589).
- Check: `test_own_box_is_never_listed_as_someone_elses`,
  `test_other_deployments_are_labelled_by_their_tag`.

## 2. Who paid

- Symptom: "trial GPU v100" next to "cost $0.0086".
- Root cause: barge called a run "trial" when the shared trial GPU pool had a
  free unit, which says nothing about the account.
- Fix: funding comes from the wallet's `isTrialing`; unknown is printed as
  unknown (04182e5).
- Check: `test_receipt_reports_funding_from_wallet` in `test_lifecycle.py`; every live run prints "paid from".

## 3. Serving

- Symptom: agent unsure whether a never-exiting server plus client jobs works.
- Fix: serving recipe in SKILL.md and the installed skill (4184dad).
- Check: `test_docs_never_use_the_box_agent_port` keeps the recipe off port
  8000.
- Gap: no live replay of `vllm serve` on a GPU through barge.

## 4. No bids, probing by hand

- Symptom: "No bids at that shape", then "No bids even unpinned", then reading
  barge's source to find out why.
- Root cause: providers above the SDL price never bid, so an empty list has
  no reason attached.
- Fix: `diagnose()` reads `/gpu-prices` and names the cause and the flags to
  try; alternatives never have less GPU memory than asked for (7de2771).
- Check: `test_diagnose.py`. Replay: fresh agent asked for an H100 under $0.50.

## 5. Bid under the cap rejected

- Symptom: "failover found bids but rejected them incoherently: says cheapest
  is $0.49/hr under a $0.60 cap yet calls it unacceptable".
- Root cause: the only cheap provider had been denied earlier in the same run.
- Fix: the diagnosis says offers under the cap came only from providers
  already tried (7de2771).
- Check: `test_diagnose.py` denied-provider case.

## 6. vLLM box never ready

- Symptom: GPU box on `vllm/vllm-openai:v0.35.0` stuck in "creating" past the
  20 minute timeout; failover leased the same provider again; a later box had
  `available_replicas: 1` at 35 minutes with ingress still 503. The agent
  concluded the 15 to 20 GB image pull was the problem and spent about $0.65
  over three leases.
- Root cause: the boot line ran `exec python`. The image ships only `python3`,
  so the container exited at once and Kubernetes restarted it forever. The
  pull was not the problem after the first lease.
- Fix: boot line finds `python3` or `python` on PATH or in a venv, and sleeps
  with a message instead of exiting when there is none; a running container
  whose agent never answers is reported as an image failure after
  `agent_grace_s`, not retried, and not held against the provider
  (e6b1830, fca0853). Image size preflight sizes the timeout (1a35a9e).
- Check: `test_boot.py` runs the real boot line under `sh`;
  `test_boot_failure_blames_image_and_does_not_retry` in `test_lifecycle.py`
  checks one attempt and cause `image`.
- Replay: ubuntu without python failed in 2m43s with the image message
  (live, 2026-12-09). Fresh agent ran the same vLLM image on CPU. Gap: GPU
  plus `vllm serve`.

## 7. Silent start

- Symptom: "output buffering means no progress visibility" for 20 minutes.
- Fix: phase lines with elapsed time and spend; `status` shows them for a box
  another process is starting (e6b1830).
- Check: `test_ready_box_reports_phases_in_order`.

## 8. Could not stop a starting box

- Symptom: "`barge down` refuses since the box never finished booting",
  so the agent closed the deployment through the Console API by dseq, which
  the rules forbid, and killed the `up` process by hand.
- Fix: `down` works in every phase and the starter stops at its next check
  without renting again (G8).
- Check: `test_down_on_a_starting_box_closes_it_and_stops_the_starter` in
  `test_lifecycle.py`. Replay: `down` during boot, live 2026-12-09; fresh agent
  cancel test.

## 9. Stale record blocked the name

- Symptom: "Stale state from the killed attempt blocks re-use of the name",
  and the agent removed the state file after checking the chain by hand.
- Fix: `ls` asks Akash about each open record and frees one only when Akash
  says it is closed; it labels a starter whose process died (b0eb589).
- Check: `test_dead_starter_is_named_by_status` and `test_missing_is_not_closed`
  in `test_lifecycle.py`. Gap: no live replay of a killed `up`.

## 10. Spend by hand

- Symptom: agent built its own table of "~$0.17", "~$0.20" estimates.
- Fix: `barge cost` with no name, failed attempts in the ledger, Akash's
  billed amount where it has one (74ecd95, G10).
- Check: `test_cost_single_box_and_account_summary` in `test_lifecycle.py`.

## 11. Block time

- Symptom: "blocks are ~6s, boxes cost ~25% more than the displayed cap".
- Measured: 5.84 s average over 50 blocks on 2026-12-09; barge uses 7.5 s.
  Billed amounts from `/deployment-spend` came in at or below barge's
  estimates on the boxes checked, so the effect on real cost is not settled.
- Status: open. Receipts now print the uact/block and block time used, and
  `barge cost` shows billed beside estimated, so the drift is visible.

## 12. Quoted command after `--`

- Symptom: `/usr/bin/bash: line 1: python3 -c '...': command not found`.
- Fix: one argument after `--` is a shell line; several stay argv (fca0853).
- Check: `RunCommandTest`. Replay: fresh agent.

## 13. Advice below what was asked for

- Symptom (caught before release): an H100 user was told to try a gtx1050,
  then an A100 at the 40 GB price.
- Fix: alternatives are filtered and priced by memory variant.
- Check: `test_big_card_alternatives_use_the_big_variant_price`.

## 14. Python only in a venv

- Fix: boot line also checks `$VIRTUAL_ENV`, `/opt/venv`, `/venv`, `/.venv`,
  `/app/.venv`, `/opt/conda` (fca0853).
- Check: `test_python_only_in_a_venv_off_path_boots`. Replay: ubuntu with a
  copied venv and the system python deleted came up ready, live 2026-12-09.

## 15. Ownership tags are redacted by the Console

- Symptom: right after `down`, fresh agents saw their own just-closed box in
  `ls` as "another barge install".
- Root cause: Akash Console stores SDL env values as secrets. `GET
  /deployments/{dseq}` returns `BARGE_RUN_ID=ac-secret://s0_e2`, so
  `AkashBackend.tag()` never reads our run id. Every deployment checked on
  2026-12-09 was redacted. Orphan cleanup in `reconcile()` matches on this
  tag, so a deployment whose record was never written is never recognised
  and would bill until its escrow runs out.
- Fix: the run id now also lives in the SDL placement name,
  `dcloud-<installation>-<run>`, which the Console does not redact. `tag()`
  reads the visible env value first, then the placement name. A redacted value
  with no placement tag becomes `barge:unknown`, reported by `gc` and labelled
  "barge, owner unknown" by `ls`; it is never closed automatically.
- Check: `test_sdl_carries_the_tag_in_the_placement_name`,
  `test_unknown_tag_is_reported_not_closed`, `test_redacted_env_falls_back_to_the_placement`.
- Replay: a live CPU box stored `BARGE_RUN_ID=ac-secret://s0_e2` and a
  visible `dcloud-3d8420b91bc7f1fb-451fa4a1ab75b1e1` placement; `tag()` returned
  the installation and run. Deployments made before this fix stay unknown.

## 16. Closed while starting reads as still starting

- Symptom: `barge status job1` kept printing "box job1 is still starting;
  run `barge ls` again" after `down` closed it.
- Root cause: `Box.attach` checks only for a URL; a box closed while starting
  never had one.
- Fix: `Box.attach` builds a closed view when the record is closed and has no
  URL. `status` answers from the record, and a second `down` says "already
  closed" instead of printing a receipt.
- Check: `test_closed_starting_box_reports_closed`.

## 17. Fresh-agent findings (2026-12-09 sandbox run)

Five agents with no context used only `barge` and SKILL.md. All finished
with zero of their boxes open; both deployments checked were closed on chain.

- [x] `up` logged "leased" after `down`. A stop check now runs after
  `POST /leases`, before the progress line, so a cancelled start never claims
  a lease. Check: `test_down_on_a_starting_box_closes_it_and_stops_the_starter`.
- [x] Image failure gives no exact fix. The boot verdict now names the apt and
  apk `--setup` lines and says the wait covers setup. The old "check with
  `--gpus 0`" advice is gone. Check:
  `test_boot_verdict_names_a_setup_command`.
- [x] `[0m03s]` read as an ANSI escape. Progress is `[00:03]`.
  Check: `test_clock_uses_minutes_and_seconds`.
- [x] Plain `ls` had no count. It now ends with "N open on this machine".
- [x] "Akash says the whole account spent" now says "all installs plus Console
  activity".
- [x] Receipt said the billed amount is in `cost`; it now says it appears
  after a few minutes.
- [x] `get` of a missing file printed raw JSON. It now names the file and
  points at `barge files NAME`. Check: `test_get_names_the_missing_file`.
- [x] `wait` on a nonzero exit printed nothing. It now says
  "job NAME failed with exit N". Check:
  `test_wait_says_which_job_failed_and_with_what`.
- [x] A second `down` reprinted a receipt. It now says "already closed".
  Check: `test_closed_starting_box_reports_closed`.
- [x] SKILL.md says `--setup` runs after the agent and also first. It now
  states both modes plainly.
- [x] Setup that runs before the agent had no visible output. A successful
  setup now prints its last ten lines. Check:
  `test_successful_setup_shows_its_output`.
- [x] `status` of a starter whose process died did not say so. It now carries
  `process_alive` and the next step names the dead starter. Check:
  `test_dead_starter_is_named_by_status`.
- [x] `cost NAME` printed JSON without `--json`. It now prints a small table,
  and `ls` has a header row.
- [x] A budget below the worst case gave no fix. The error now names the exact
  higher budget. Check: `test_budget_error_names_the_fix`.
- GPU memory is invisible before renting: `--gpu a100` leased a 40 GB card,
  and the diagnosis said "64 free with 80Gi" with no flag that reaches them.
- `--gpu a100:80Gi` and other unknown model strings go into the SDL unchecked.
- `--budget` must be at least `max-usd-hr x hours`, so it cannot cap below
  the worst case, though SKILL.md calls it the hard total; its error gives no fix.
- The diagnosis says "already tried in this run" for a provider the user denied.
- `--mem 32Gi --disk 40Gi` suggestions come with no reason and changed nothing.
- `quote` prints reasons, not bids, when nothing fits, though SKILL.md says it
  shows every bid; `--json quote` ran over 3 minutes with no progress.
- `cost NAME` prints JSON without `--json`; `ls` has no headers.

## 18. Stopped by a `down` the agent did not run

- Symptom: agent d's `up vl` on the vLLM image ended at 11m39s with
  "barge: stopped by `barge down`". Agent d never ran `down` and concluded
  barge had stopped the box by itself.
- Root cause: a second agent (an OpenCode session picking up after this one
  hit a usage limit) ran `trial/d/bin/barge down vl` at 03:00:55Z to stop
  billing. Its log says so. Barge did what it was told; the record had
  `cancel` set and note "closed while starting".
- Earlier guess, now ruled out: `ls` cannot cancel a start.
  `_stop_requested` reads only the `cancel` flag that `down` writes.
- Gap: the message does not say who stopped the box. Fix plan: `down`
  records pid, host and time in `cancel`, and the starter prints them. Also
  delete the unreachable lines after `return` in `_stop_requested`.
- Also seen: `leased ... cpu at $0.00/h` for a $0.0035/h box looks free;
  show enough digits. The image estimate (21 min) overshot a 4 minute start.

## 19. Test agents left running

- Symptom: 12 `box/agent.py` processes with parent pid 1, still listening on
  local ports, found 2026-12-09.
- Root cause: tests start agents through the AgentProcess helper and the fake backend
  and stop them in code that a failing assertion skips.
- Fix: both register an `atexit` kill when they start an agent.
- Check: `test_fakes_kills_agents_and_jobs_at_exit` in `tests/test_invariants.py`.
