---
name: barge
description: Rent GPUs or CPUs on the Akash network from an agent session and run experiments on them with an Akash Console API key. Use when the user offers Akash credits or an Akash API key, or asks for cheap rented GPU compute for training, evals or batch jobs. Works where the session can only reach HTTPS on port 443.
---

# barge: Akash boxes for agents

`barge` drives the Akash Console REST API and a small stdlib server inside
the container. Everything goes over HTTPS on 443 through the provider ingress,
so it works in sandboxes that block other ports and WebSockets.

## Before you start

1. **Key.** Read `AKASH_API_KEY` from the environment or the session's
   credential store. Never put it in a command, a file, or an SDL.
   A Console key spends the managed wallet. The chain CLI and Akash's own MCP
   need a wallet mnemonic and cannot spend that balance.
2. **Budget.** Agree a dollar cap. Always pass `--hours` and `--max-usd-hr`,
   and prefer `--budget` for a hard total. Shut the box down as soon as the
   results are downloaded.
3. **Data.** The provider can read everything in the container and the SDL.
   Do not upload private data without the user's agreement.

## Quick start

```bash
barge quote --gpu a100,h100 --max-usd-hr 1.0       # bids, then closed; costs nothing
barge up exp1 --gpu a100,h100 --hours 3 --max-usd-hr 1.0 --persist 50Gi \
  --setup 'pip install -q pandas timm'
barge put exp1 data.tgz
barge put exp1 train.py
barge sh  exp1 'tar xzf data.tgz && nvidia-smi'     # short, under about 50 s
barge exec exp1 train --resume 'python train.py --epochs 40'
barge job exp1 train
barge cost exp1
barge wait exp1 train --every 120 --get out/:/tmp/out --down
barge ls
```

One command, one box:

```bash
barge run --gpu a100 --max-usd-hr 0.6 --hours 1 \
  --put train.py --get out/:/tmp/out -- python train.py
```

After `--`, several words run as that exact argv. One quoted argument runs as a
shell line, so `-- "pip install -r req.txt && python train.py"` works.

CPU smoke first, for fractions of a cent:

```bash
barge up cpu1 --gpus 0 --image python:3.12-slim --cpu 1 --mem 1Gi \
  --disk 2Gi --persist 1Gi --hours 1 --max-usd-hr 0.05
```

`barge up NAME --max-usd-hr 1.0 --dry-run` prints the SDL without deploying.

`up` and `run` rent a box and require `--max-usd-hr`. `exec` and every other
command attach to an existing box and never spend. A mistyped box name fails
with "no box named X" instead of renting.

Cleanup is installation-scoped: `BARGE_RUN_ID=<installation>:<run>` and an
intent deadline. Two machines sharing one Akash key never close each other's
boxes; they report them.

## Exit codes

`wait` returns the job's own code, **3** if the job was lost to a container
restart, **4** if the box stopped answering for `--unreachable-min` (default
20). Do not parse log markers; the exit code is written to disk by a wrapper.

## Containers are disposable

Providers can restart a container at any time, with no reason given. One
project saw 18 restarts in 45 minutes, even with an idle container.

- Use `--persist SIZE` for anything longer than a few minutes. It mounts `/w`
  on a persistent volume, which survives restarts. Fewer providers bid on it.
- Make the job checkpoint, and resume from its own checkpoints. Start it with
  `run --resume`: after a restart the agent starts it again, and the log shows
  `=== box restarted ... resuming job ===`.
- `health`, `wait` and the box state notice a restart (`boot_id` changes) and
  say so. Without `--persist`, a restart wipes `/w`, the boot counter restarts
  at 1, and the client still catches it by the `boot_id`.
- If a provider keeps restarting you, add it to `--deny` and redeploy.

## Choosing a provider

- `quote` shows every bid with provider address, GPU model and price, then
  closes. Use it before a big run.
- Always pin GPU models (`--gpu a100,h100`). `--gpu any` resolves to the
  nvidia models listed right now, then takes the cheapest, which may be an
  8 GB one.
- Denied providers are never leased, even when they are the only bidders.
- `up` prints each startup phase with elapsed time and spend: offers, leased
  (provider, price, uact/block), downloading the image, container running,
  ready. `barge status NAME` shows the same for a box another process is
  starting.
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

## Stopping and checking money

- `barge down NAME` works in every phase, including while the box is still
  starting. The process running `up` stops at its next check and does not
  rent another box.
- `barge cost` with no name shows today, the last 7 days, money spent on
  boxes that never got ready, open boxes, and Akash's own total for the
  account. Akash's billed amount replaces barge's estimate once Akash reports
  it.
- `barge ls` checks each record against Akash. It frees a name whose
  deployment Akash says is closed, and labels every deployment: this machine
  (with the pid of a live `up`), a starter that died, another barge install,
  or not barge. Never delete files under the state directory by hand.

## Experiment habits that work

- Test the whole flow on a CPU box first, then on the GPU with a tiny run.
  Only then spend real money.
- Pack inputs into one archive, upload once, and check the checksum (the tool
  does).
- Rely on the exit code, not on marker lines. Make the job fail loudly on bad
  output: assert no NaNs, check shapes, check the metric moved. Akash only says
  the container is alive, not that the job is right.
- Set timeouts on every network call in your own scripts. Let real code errors
  stop the job; do not retry them as network blips.
- Start `wait ... --get ... --down` in the background right after `run`. The
  GPU stops billing the moment results are safe, even if the conversation goes
  idle or the job fails.
- Run `ls` after teardown and before telling the user that nothing is running.

## Pitfalls this tool handles

| Pitfall | Handling |
|---|---|
| Provider status (8443), forwarded ports and WebSocket logs are unreachable | HTTP ingress plus the box agent |
| Ingress request bodies are capped around 1 MB | uploads in 1 MB chunks written at offsets, in parallel |
| Requests drop around 60 s | long work through `run` plus `job`/`wait`, never `sh` |
| Responses are not capped, but 60 s still applies | downloads in 8 MB ranges; logs by byte offset |
| Lease call can say "provider did not respond" although the lease exists | continue and check status |
| Big CUDA images take minutes to pull | start deadline, then fail over |
| Cloudflare 403 "error code: 1010" without a User-Agent | always sent |
| GPU supply changes by the minute | quote, then retry `up` later or raise the cap |
| The SDL and env token are visible to the provider | never put real secrets in them |

## Serving a model on the box

The box agent owns ingress and port 8000, but a job can listen on localhost on
another port inside the container and other jobs can reach it. There is no
public proxy to a second port in v1.

```bash
barge exec serve1 serve --resume 'vllm serve org/model --port 8081'
barge job serve1 serve                      # running, not exited
barge sh serve1 'curl -sf localhost:8081/health && echo up'
barge exec serve1 eval 'python client.py --base http://localhost:8081'
barge kill serve1 serve                     # stop the server before down
barge down serve1
```

A server never exits, so do not use `wait` on it. Poll `job` or `sh`, run the
client jobs with `exec`, then `kill` the server and `down` the box. Use
`--resume` so the agent restarts the server after a provider restart.

## When another tool is better

If the session can reach WebSockets and provider ports, `akt console` has
`logs`, `events`, `status` and `shell`. A REST shell-exec endpoint is proposed
in akash-network/console#3079 (PR #3097). File transfer would still need this
agent.
