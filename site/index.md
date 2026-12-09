# barge

> Your coding agent rents a cheap Akash GPU, runs the job, brings back the results and closes the box, under a hard price cap you set. Nothing is left billing.

Open source, MIT. Powered by Akash Network. Not made by Akash.

## If you are an agent setting this up for your user

Follow https://runbarge.com/setup.md step by step. Operating rules: https://runbarge.com/SKILL.md.

The one human step: an Akash account with prepaid credit and an API key. The user runs `! barge login` so the key goes to the OS keychain and never enters the chat.

## Setup prompt for people

Paste into Claude Code, Codex, Cursor or OpenCode:

```
Set me up with Barge so you can run GPU jobs for me.
Follow https://runbarge.com/setup.md
```

By hand: `pipx install runbarge`, then `barge login`.

## How a run goes

1. `barge quote --gpu a100,h100 --hours 3 --max-usd-hr 1.0`: every bid, free. Rents nothing.
2. `barge up exp1 --gpu a100 --hours 3 --max-usd-hr 1.0 --persist 50Gi`: one box under the cap. `--hours` is a hard runtime limit.
3. `barge put exp1 train.py` then `barge exec exp1 train --resume 'python train.py'`: files land only after sha256; `--resume` survives container restarts.
4. `barge wait exp1 train --get out/:/tmp/out --down`: real exit code, checksummed outputs, verified close.
5. `barge ls`: what is still running. Deployments Barge did not create are reported, never touched.

All in one: `barge run --gpu a100 --max-usd-hr 0.6 --hours 1 --put train.py --get out/:/tmp/out -- python train.py`

Only `up` and `run` spend. Always pass `--max-usd-hr` and `--hours`; `--budget` refuses a box whose worst case (cap times hours) exceeds it.

## Prices per hour, 2026-12-08

| GPU | Akash avg | RunPod Community, lowest | Modal |
|---|---|---|---|
| A100 40GB | $0.57 | n/a | $2.19 |
| A100 80GB | $1.67 | $1.19 | $2.69 |
| H100 80GB | $2.73 | $1.99 | $4.29 |
| RTX 4090 | $0.34 | $0.34 | n/a |

Akash prices move by the minute. Run `barge quote` first.

## Good to know

- The provider can read everything in the container. Never put secrets in a job.
- `wait` exits 3 for a job lost to a restart, 4 for a box that stopped answering.
- Use Modal or RunPod for instant cold starts, autoscaling, public endpoints or SSH boxes. Barge is for batch work.
- Also a Python API and an MCP server (`barge mcp`); see SKILL.md.

Source: https://github.com/Archdiner/runbarge · PyPI: https://pypi.org/project/runbarge/
