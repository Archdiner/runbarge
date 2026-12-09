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
| 15 | 2026-12-09 | own box shown as "another barge install"; tags unreadable | open |
| 16 | 2026-12-09 | `status` on a box closed while starting says "still starting" | open |
| 17 | 2026-12-09 | fresh-agent friction list, not yet fixed | open |
| 18 | 2026-12-09 | live booting box stopped with "stopped by `barge down`" nobody ran | open |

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
- Check: `ReceiptTest` in `test_starting.py`; every live run prints "paid from".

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
  `test_akash_create.py` checks one attempt and cause `image`.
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
- Check: `test_starting.py`, the stop test in `test_akash_create.py`.
  Replay: `down` during boot, live 2026-12-09; fresh agent cancel test.

## 9. Stale record blocked the name

- Symptom: "Stale state from the killed attempt blocks re-use of the name",
  and the agent removed the state file after checking the chain by hand.
- Fix: `ls` asks Akash about each open record and frees one only when Akash
  says it is closed; it labels a starter whose process died (b0eb589).
- Check: `test_inventory.py`. Gap: no live replay of a killed `up`.

## 10. Spend by hand

- Symptom: agent built its own table of "~$0.17", "~$0.20" estimates.
- Fix: `barge cost` with no name, failed attempts in the ledger, Akash's
  billed amount where it has one (74ecd95, G10).
- Check: `test_cost.py`.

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
- Fix plan: carry the run id outside `env`. The placement name (today the
  fixed `dcloud`) and the args survive storage. Treat `ac-secret://` as
  "barge, owner unreadable", never as another install, and label a dseq from
  a locally closed record as "this machine, closing".

## 16. Closed while starting reads as still starting

- Symptom: `barge status job1` kept printing "box job1 is still starting;
  run `barge ls` again" after `down` closed it.
- Root cause: `Box.attach` checks only for a URL; a box closed while starting
  never had one.
- Fix plan: closed record without URL gives a closed view for `status`,
  `cost`, `down` and "closed; start a new one with barge up" elsewhere.

## 17. Fresh-agent findings (2026-12-09 sandbox run)

Five agents with no context used only `barge` and SKILL.md. All finished
with zero of their boxes open; both deployments checked were closed on chain.

- `up` logged "leased" after `down` closed the deployment (chain closed, no
  leak). Check `should_stop` right before and after `POST /leases`.
- Image failure message gives no exact command. Add the apt and apk
  `--setup` lines; drop "check with --gpus 0" when already on CPU.
- SKILL.md says `--setup` runs after the agent and also first. Say when.
- Setup that runs before the agent has no visible output.
- `[0m03s]` progress prefix reads as an ANSI escape. Use `[00:03]`.
- Plain `ls` has no "ours open" count.
- "Akash says the whole account spent" is read as this install's spend.
- Receipt says billed amount is in `cost`; it lags several minutes.
- `status` of a starter whose process died does not say so.
- `get` of a missing file prints `box HTTP 404: {"error": "missing"}`.
- `wait` on a job that exits nonzero prints nothing.
- A second `down` reprints a full receipt instead of "already closed".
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

## 18. A booting box was stopped by something other than `down`

- Symptom: agent d's `up vl` on the vLLM image ended at 11m39s with
  "barge: stopped by `barge down`". The agent never ran `down`. Its state dir
  was its own, so no other process could have written that record.
- Suspected cause (not confirmed): `ls` during boot. `inventory` frees a
  record when `deployment_state` says `missing` (any 404). If the Console
  404s a live deployment for a moment, `ls` marks the record closed, and the
  starter's `should_stop` reads `closed` as a cancel and closes the box. The
  message then blames `down`.
- Fix plan: free a record only on an explicit `closed` state, never on 404
  alone, and never while the starter still holds its lock. The starter
  cancels only on the `cancel` flag that `down` writes. The message names
  what stopped it.
- Also seen: `leased ... cpu at $0.00/h` for a $0.0035/h box looks free;
  show enough digits. The image estimate (21 min) overshot a 4 minute start.
