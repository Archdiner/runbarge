---
name: barge
description: Rent GPUs or CPUs on the Akash network from an agent session and run experiments on them with an Akash Console API key. Use when the user offers Akash credits or an Akash API key, or asks for cheap rented GPU compute for training, evals or batch jobs. Works where the session can only reach HTTPS on port 443.
---

# barge: Akash boxes for agents

`barge` drives the Akash Console REST API and a small stdlib server inside
the container. Everything goes over HTTPS on 443 through the provider ingress,
so it works in sandboxes that block other ports and WebSockets.

## Before you start

1. **Key.** Read `AKASH_API_KEY` from the environment or store it with
   `barge login`. Never put it in a command, a file, or an SDL.
   A Console key spends the managed wallet. The chain CLI and Akash's own MCP
   need a wallet mnemonic and cannot spend that balance.
2. **Safety defaults.** Run `barge init` once to write
   `~/.config/barge/config.toml` with default spend limits
   (`budget_usd_per_day = 10.0`, `require_pilot = false`, `deny = ""`).
   Pass `--budget-per-day`, `--require-pilot`, `--deny`, `--force`, or
   `--config-path` to customize it.
3. **Budget.** Agree a dollar cap. Always pass `--hours` and `--max-usd-hr`,
   and prefer `--budget` for a hard total. Shut the box down as soon as the
   results are downloaded, then verify with `barge canary --json`.
4. **Data.** The provider can read everything in the container and the SDL.
   Do not upload private data without the user's agreement.

## Quick start

```bash
barge init
barge inventory --gpu a100,h100 --json              # instant free GPUs and largest provider slots; no deployment
barge quote --gpu a100,h100 --max-usd-hr 1.0       # bids, then closed; costs nothing
barge up exp1 --gpu a100:80Gi --preset pytorch --hours 3 --max-usd-hr 1.0 \
  --budget 2.50 --persist 50Gi --setup 'pip install -q pandas timm'
barge put exp1 data.tgz
barge put exp1 train.py
barge files exp1 --json                             # list /w (check truncated flag)
barge sh  exp1 'tar xzf data.tgz && nvidia-smi'     # short, under about 50 s
barge exec exp1 train --resume 'python train.py --epochs 40'
barge job exp1 train --json                         # state, exit code, log tail
barge cost exp1
barge wait exp1 train --every 120 --get out/:/tmp/out --down
barge logs exp1 train                               # works even after --down (served from local cache)
barge canary --json                                 # verify ours == 0 and active == 0
```

One command, one box:

```bash
barge run --gpu a100 --max-usd-hr 0.6 --hours 1 --budget 0.6 \
  --put train.py --get out/:/tmp/out -- python train.py
```

After `--`, several words run as that exact argv. One quoted argument runs as a
shell line, so `-- "pip install -r req.txt && python train.py"` works. When
`barge run` combines `--put` with `--setup`, all `--put` uploads finish before
`--setup` runs (unless the image lacked Python and bootstrapped it at container
boot). Pass `--keep-on-fail` to `wait` or `run` to keep the box open if the job
exits non-zero; otherwise `--down` caches the full job log locally so
`barge logs NAME JOB` still works after teardown.

CPU smoke first, for fractions of a cent:

```bash
barge up cpu1 --gpus 0 --image python:3.12-slim --cpu 1 --mem 1Gi \
  --disk 2Gi --persist 1Gi --hours 1 --max-usd-hr 0.05
```

`barge up NAME --max-usd-hr 1.0 --dry-run` prints the SDL without deploying.

`up` and `run` rent a box and require `--max-usd-hr`. `exec` and every other
command attach to an existing box and never spend. A mistyped box name fails
with "no box named X" instead of renting. Directory downloads (`barge get BOX out/ ./out` or `--get out/:.`) stage and
verify every file before moving them into place; dedicated subfolders are
swapped atomically, `.` merges verified files without deleting existing siblings,
and `/`, `$HOME`, and parent directories are refused.

Cleanup is installation-scoped: `BARGE_RUN_ID=<installation>:<run>` and an
intent deadline. Two machines sharing one Akash key never close each other's
boxes; they report them.

## Presets and GPU variants

- `--preset vllm|pytorch|pytorch-devel|whisper` selects a curated image and setup:
  - `vllm`: `vllm/vllm-openai:v0.6.4.post1`
  - `pytorch`: `pytorch/pytorch:2.5.1-cuda12.4-cudnn9-runtime` (slim CUDA runtime)
  - `pytorch-devel`: `pytorch/pytorch:2.5.1-cuda12.4-cudnn9-devel` (includes `gcc` and `nvcc` for Triton, `torch.compile`, and C extensions)
  - `whisper`: `python:3.12-slim` with `pip install -q faster-whisper`
- `--gpu a100:80Gi` (or `a100:40Gi`, `a100,h100`) pins the GPU model and optional
  VRAM size (`model:ram`). `barge quote` reports `ram_gi` when providers
  advertise VRAM.

## JSON output and exit codes (breaking changes in 0.2.0)

Pass `--json` on any verb (for example `barge job exp1 train --json` or
`barge ls --json`) to receive **one single JSON document on stdout**:
`{"outcome": "...", "exit_code": 0, "message": "...", "next": [...], ...}`.
Progress lines, logs, and notices go to stderr so stdout stays machine-parseable.

**Breaking change from 0.1.x:** In 0.2.0, `barge` no longer passes raw remote
process exit codes straight through as CLI exit codes. Every outcome kind maps
to a fixed, non-colliding exit code (`0` through `15`), including `1` for any
non-zero remote job failure (`job_failed`, with the raw remote code in
`job_exit` and the error message) and new code `15` (`unexpected_spend`) for
`barge canary`. Termination by an OS signal exits `128 + sig` (for example
`143` for `SIGTERM`, `130` for `SIGINT`):

| Exit | Outcome | Meaning |
|---|---|---|
| `0` | `ok` | Command succeeded |
| `1` | `job_failed` | Remote job exited non-zero (names job and raw `job_exit` code) |
| `2` | `invalid_input` | Bad CLI flags, arguments, config, or names |
| `3` | `job_lost` | Job lost to container restart or closed deployment |
| `4` | `box_unreachable` | Box stopped answering for `--unreachable-min` (default 20) |
| `5` | `close_unconfirmed` | Akash did not confirm close; inspect `barge ls` and `barge gc --yes` |
| `6` | `budget_exceeded` | Hard `--budget` or daily `budget_usd_per_day` cap reached |
| `7` | `download_failed` | `get` or SHA-256 verification failed |
| `8` | `partial_inventory` | `jobs`, `cost`, `ls`, `status`, or `doctor` saw partial results |
| `9` | `corrupt_state` | Damaged `store.db` or `installation.id`; run `barge doctor --repair` |
| `10` | `no_offer` | No acceptable bids under cap or filters |
| `11` | `start_failed` | Boot, setup, or `/health` timed out |
| `12` | `cancelled` | Cancelled by user or runtime deadline reached |
| `13` | `akash_rejected` | Console API key or request rejected |
| `14` | `not_found` | Box, job, or remote path does not exist |
| `15` | `unexpected_spend` | `barge canary` found unexpected or still-billing deployments |

Do not parse log markers; the exit code is written to disk by a wrapper.

## Containers are disposable

Providers can restart a container at any time, with no reason given. One
project saw 18 restarts in 45 minutes, even with an idle container.

- Use `--persist SIZE` for anything longer than a few minutes. It mounts `/w`
  on a persistent volume, which survives restarts. Fewer providers bid on it.
- Make the job checkpoint, and resume from its own checkpoints. Start it with
  `exec --resume` or `run --resume`: after a restart the agent starts it again,
  and the log shows `=== box restarted ... resuming job ===`.
- `status`, `wait`, and the box state notice a restart (`boot_id` changes) and
  say so. Without `--persist`, a restart wipes `/w`, the boot counter restarts
  at 1, and the client still catches it by the `boot_id`.
- If a provider keeps restarting you, add it to `--deny` and redeploy.

## Choosing a provider

- `barge inventory --gpu a100 --json` inspects live Akash GPU prices and online
  provider free slots (`gpus`, `cpu`, `mem_gi`, `disk_gi`, `persist_gi`) in one
  read-only call without creating a deployment.
- `barge quote` shows every bid with provider address, GPU model, `ram_gi`, and
  price, then closes. Use it before a big run. If a VRAM-qualified filter like
  `a100:40Gi` returns no offers, check untagged (`ram_gi=null`) providers with
  `--gpu a100`.
- Always pin GPU models (`--gpu a100,h100` or `--gpu a100:80Gi`). `--gpu any`
  resolves to the nvidia models listed right now, then takes the cheapest,
  which may be an 8 GB one.
- Denied providers are never leased, even when they are the only bidders.
- `up` prints each startup phase on stderr with elapsed time and spend:
  offers, leased (provider, price, uact/block), downloading the image,
  container running, ready. `barge status NAME` shows the same for a box
  another process is starting.
- Before renting, `up` reads the image size from its registry, prints the
  expected download time and cost, and stretches the start timeout to fit
  unless you pass `--start-timeout`.
- If the provider does not bring the box up in time, `up` closes it, denies it
  for this run, and tries the next one (`--retries`, default 2). Barge
  remembers this across runs: a provider that failed this image goes last next
  time, and one that started it before is preferred within 25% of the
  cheapest price.
- If the container runs but the barge agent never answers, the image is the
  problem, not the provider. `up` stops after `agent_grace_s` (180 s) and does
  not retry elsewhere. The image needs `sh` and `python3` or `python`, on PATH
  or in a venv (`$VIRTUAL_ENV`, `/opt/venv`, `/venv`, `/.venv`, `/app/.venv`,
  `/opt/conda`).
- `--setup` has two modes. With a python image, the agent starts and `--setup`
  runs as a job; the box opens only when setup exits 0. With no python
  anywhere, setup runs before the agent and must install python. A failed
  setup closes the box and prints its last output. A successful setup prints
  its last ten lines.
- When there is no acceptable offer, the error names the reason (model sold
  out, cap below the market, box too large for free supply, offers only from
  providers already tried) and lists flags to try next. Use them instead of
  probing by hand.

## Stopping, checking money, and recovering state

- `barge down NAME` works in every phase, including while the box is still
  starting. The process running `up` stops at its next check and does not
  rent another box.
- `barge files NAME [PATH]` lists files under `/w` (up to 10,000 entries);
  check `"truncated": true` in `--json` output if `/w` has more files.
- `barge cost` with no name shows today, the last 7 days, money spent on
  boxes that never got ready, open boxes, and Akash's own total for the
  account. Akash's billed amount replaces barge's estimate once Akash reports
  it.
- `barge ls` checks each record against Akash. It frees a name whose
  deployment Akash says is closed, and labels every deployment: this machine
  (with the pid of a live `up`), a starter that died, another barge install,
  or not barge. Never delete files under the state directory by hand.
- `barge canary --json` compares every active deployment on the Akash account
  against local records and reports `active`, `ours`, `unexpected`, and
  `closed_but_active`. Exits `15` (`unexpected_spend`) if anything unexpected is
  still billing. Always check `ours == 0` (and `active == 0` on a dedicated
  account) before telling the user teardown is complete.
- **Corrupt state recovery (exit 9).** If `store.db` or `installation.id` is
  damaged, commands fail closed with exit code `9` (`corrupt_state`) so open
  deployments are never orphaned. Run `barge doctor --repair --json` to rebuild
  the database from the `installation.id` mirror. If both are damaged, pass the
  saved id explicitly: `barge doctor --repair --install-id <id> --json`.

## Experiment habits that work

- **Debug with `up` once + `put`/`exec`; use `run` for finished scripts.**
  Renting once and iterating with `barge put` and `barge exec` avoids paying a
  fresh bid wait and image pull on every debug cycle.
- Test the whole flow on a CPU box first, then on the GPU with a tiny run.
  Only then spend real money.
- On job failure, Barge saves the full log under `~/.local/share/barge/logs/`
  (reported as `log_path` in `--json`) before closing the box, so you can read
  the top of a traceback even after `--down`.
- Pack inputs into one archive, upload once, and check the checksum (the tool
  does).
- Rely on the exit code, not on marker lines. Make the job fail loudly on bad
  output: assert no NaNs, check shapes, check the metric moved. Akash only says
  the container is alive, not that the job is right.
- Start `wait ... --get ... --down` in the background right after `exec` (or use
  `run`). The GPU stops billing the moment results are safe, even if the
  conversation goes idle or the job fails.
- Run `barge ls` and `barge canary --json` after teardown and before telling the
  user that nothing is running.

## Pitfalls this tool handles

| Pitfall | Handling |
|---|---|
| Provider status (8443), forwarded ports and WebSocket logs are unreachable | HTTP ingress plus the box agent |
| Ingress request bodies are capped around 1 MB | uploads in 1 MB chunks written at offsets, in parallel |
| Requests drop around 60 s | long work through `run` or `exec`/`wait`, never `sh` |
| Responses are not capped, but 60 s still applies | downloads in 8 MB ranges; logs by byte offset |
| Lease call can say "provider did not respond" although the lease exists | continue and check status |
| Big CUDA images take minutes to pull | start deadline, then fail over |
| Cloudflare 403 "error code: 1010" without a User-Agent | always sent |
| GPU supply changes by the minute | quote, then retry `up` later or raise the cap |
| The SDL and env token are visible to the provider | never put real secrets in them |

## Serving a model on the box

The box agent owns ingress and its reserved control port. Always bind your
model server on `localhost` on port `8081` (or another non-control port); other
jobs and `barge sh` can reach it on `http://localhost:8081`. There is no public
proxy to a second port in v1.

```bash
barge up serve1 --preset vllm --gpu a100:80Gi --hours 2 --max-usd-hr 1.0 --budget 2.0
barge exec serve1 serve --resume 'vllm serve org/model --port 8081'
barge job serve1 serve --json                 # running, not exited
barge sh serve1 'curl -sf http://localhost:8081/health && echo up'
barge exec serve1 eval 'python client.py --base http://localhost:8081'
barge kill serve1 serve                       # stop the server before down
barge down serve1
barge canary --json
```

A server never exits, so do not use `wait` on it. Poll `job` or `sh`, run the
client jobs with `exec`, then `kill` the server and `down` the box. Use
`--resume` so the agent restarts the server after a provider restart.

## When another tool is better

If the session can reach WebSockets and provider ports, `akt console` has
`logs`, `events`, `status` and `shell`. A REST shell-exec endpoint is proposed
in akash-network/console#3079 (PR #3097). File transfer would still need this
agent.
