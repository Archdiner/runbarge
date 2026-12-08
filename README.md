# skygpu

Cheap, restart-tolerant GPU boxes on Akash, controlled over HTTPS on 443.

```
skygpu up exp1 --gpu a100,h100 --hours 3 --max-usd-hr 1.0 --persist 50Gi
skygpu put exp1 data.tgz
skygpu run exp1 train --resume "python train.py --epochs 40"
skygpu wait exp1 train --get out/:/tmp/out --down
```

Working name. The spec's naming decision is Barge or agentgpu; `skygpu`
is fine for now and is the name the folder and package already use.

## What is verified

| Check | Status |
|---|---|
| CPU box: probe, up, put 3 MB, resumable job, wait with download, down, ls | passed 2026-12-08 |
| Fake backend: put/get 0 B to 3.5 MB, checksums, jobs, kill, lost job (exit 3), restart, resume | `python -m unittest` |
| Real GPU smoke (A100) | not yet run; the first `skygpu up --gpu a100` is the test |

Restart data is anecdotal until the ledger says otherwise. One account saw
container lifetimes of 39, 36, 30, 4.7, 4.5 and 4 minutes, then 18 restarts in
45 minutes, across three providers. `skygpu ledger --providers` is how that
claim gets tested instead of repeated.

## Install

```bash
cd skygpu
python3 -m pip install -e .
export AKASH_API_KEY=...        # console.akash.network -> Settings -> API Keys
```

No wallet, no mnemonic, no `provider-services`. The Console key spends the
same credit-card ACT balance the Console shows. The chain CLI and Akash's own
MCP need a mnemonic and cannot spend that balance.

## Quickstart

```bash
# What would this request cost? Opens a deployment, reads bids, closes it.
skygpu quote --gpu a100,h100 --hours 3 --max-usd-hr 1.0

# Print the SDL without deploying.
skygpu up exp1 --gpu a100 --persist 50Gi --dry-run

# Rent, then drive it.
skygpu up exp1 --gpu a100,h100 --hours 3 --max-usd-hr 1.0 --persist 50Gi \
  --setup 'pip install -q pandas timm'
skygpu put exp1 data.tgz
skygpu put exp1 train.py
skygpu sh  exp1 'tar xzf data.tgz && nvidia-smi'
skygpu run exp1 train --resume 'python train.py --epochs 40'
skygpu job exp1 train
skygpu logs exp1 train --tail 6000
skygpu cost exp1
skygpu wait exp1 train --every 120 --get out/:/tmp/out --down
skygpu ls
```

One command, one box:

```bash
skygpu run --gpu a100 --max-usd-hr 0.6 --hours 1 \
  --put train.py --get out/:/tmp/out -- python train.py
```

CPU smoke, fractions of a cent:

```bash
skygpu up cpu1 --gpus 0 --image python:3.12-slim --cpu 1 --mem 1Gi --disk 2Gi \
  --persist 1Gi --hours 1 --max-usd-hr 0.05
```

Box options: `--gpu a100,h100` (comma list, or `any`), `--gpus`, `--cpu`,
`--mem`, `--disk`, `--persist`, `--image`, `--setup`, `--hours`,
`--max-usd-hr`, `--max-uact`, `--deny`, `--retries`, `--start-timeout`,
`--budget`, `--require-pilot`.

## Python

```python
import skygpu

with skygpu.Box(gpu=["a100", "h100"], max_usd_hr=1.0, hours=3,
                persist="50Gi") as box:
    box.put("data.tgz")
    job = box.run("train", "python train.py", resume=True)
    job.wait(get=["out/"])          # raises the job's code on failure

result = skygpu.run("python train.py", gpu="a100", put=["train.py"],
                    get=["out/"], max_usd_hr=1.0)
print(result.exit, result.cost_usd)
```

Leaving the block always closes the box. `Box.open` / `Box.close` are the
non-context form. `Box.attach(name)` reattaches to a state file without renting.

## MCP

```bash
skygpu mcp
```

```json
{
  "mcpServers": {
    "skygpu": {
      "command": "skygpu",
      "args": ["mcp"],
      "env": {"AKASH_API_KEY": "..."}
    }
  }
}
```

Tools: `quote`, `up`, `put`, `get`, `sh`, `run_job`, `job_status`,
`wait_job`, `cost`, `down`, `list_active`.

## How it works

```
you / agent ── HTTPS 443 ──► provider ingress ──► box agent :8000 ──► /w
                                  ▲                    │
                                  │                    ├─ 1 MB PUT at an offset
                                  │                    ├─ jobs + exit file
                                  │                    └─ .boots + boot_id
                            real certificate
```

- **Only the ingress is used.** Provider port 8443, NodePort, WebSockets and
  `akt console` are unreachable from a 443-only sandbox, so none are used.
- **Readiness is `/health`, not provider status.** A 503 or 404 while the image
  pulls is "not yet", until the start deadline (10 min CPU, 20 min GPU).
- **The agent is embedded as base64 in the SDL.** Any public image with Python
  and bash works. No registry, no custom image.
- **Disposable containers.** `/health` returns a random `boot_id` and a `boots`
  counter in `/w/.boots`. With `--persist`, the counter gives an exact restart
  count. Without it, `/w` is wiped, the counter restarts at 1, and the client
  notices the `boot_id` change.
- **`run --resume`** writes the job metadata to `/w/jobs`; after a restart the
  agent relaunches it. The job must pick up from its own checkpoint.
- **Exit codes** come from a wrapper writing `$?` to `jobs/NAME.exit`, never
  from parsing log markers. `wait` returns the job's code, 3 if the job was
  lost to a restart, 4 if the box stopped answering.

## Cost controls

| Control | Behaviour |
|---|---|
| `--hours` | Hard limit; becomes `runtimeLimitHours` |
| `--max-usd-hr` | Bids above it are never taken; the SDL price ceiling enforces it |
| `--max-uact` | Optional explicit SDL ceiling; otherwise derived from `--max-usd-hr` |
| `--budget` | Total USD cap for this box; refuses if `max_usd_hr × hours` exceeds it |
| `budget_usd_per_day` | Optional in `~/.config/skygpu/config.toml`; `up` refuses over the worst case |
| `--require-pilot` | Optional policy: a run over $1 needs a finished <=$1 pilot in the ledger |
| `gc` | Closes only tracked boxes past their deadline; `--yes` required |
| `ls` | Shows untracked active deployments separately; never touches them |

`gc` does not close deployments skygpu did not create. An account can hold
unrelated always-on deployments.

## Ledger

One JSON line per box at close:

```json
{"id":"exp1","backend":"akash","provider":"akash1...","gpu":"a100",
 "usd_hr":0.5,"created":1780000000,"ready_after_s":140,"restarts":0,
 "start_failed":false,"closed":1780003600,"est_cost_usd":0.5,
 "escrow_transferred_act":0.48,"exit":0}
```

```bash
skygpu ledger --providers
# provider               boxes   ok fail  ready_s   re/h     $/h  real$/h
# akash1v0f04...             3    3    0    135.0   0.00   0.182   0.181
```

`restarts` comes from the box (`boot_id` / `boots`), not provider events.
`escrow_transferred_act` is a transfer into escrow, not spend; cost is
`usd_hr × wallclock`.

Pricing uses `usd_hr = uact_per_block × 3600 / 7.5 / 1e6 × usd_per_act`,
calibrated from escrow on 2026-12-08. Both constants are configurable.

## Security

- The box token only guards the box. The **provider can read everything in the
  container and the SDL**. Do not upload private data without agreement.
- The current Akash SDL has no secret env field (secrets are AEP-92, still on
  the roadmap). The token is a plain env var. Do not put real secrets in it.
- Keys are read from the environment or a credential store. State files are
  mode 600. `.skygpu/` is in `.gitignore`.
- Paths are confined to `/w`; `..` and absolute escapes are rejected.
- There is no unauthenticated route, not even `/health`.

## Tests

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

The fake backend runs the real agent as a subprocess: 0 B to 3.5 MB round
trips with checksums, job exit codes, kill, lost job, a restart that changes
`boot_id` and increments `boots`, and a resumable job relaunched after restart.

## Not built yet

- M2 is the MCP surface above; resources and prompts are not exposed.
- M3: directory get as tar, log follow by offset across calls, output
  validation hook, more image presets, warm-image provider hints.
- M4: a second backend (RunPod or Vast) when Akash has no acceptable bid.
- PyPI release. Editable install for now.

## Corrections to the first draft of this project

These came from the real spec (sections 1 to 8) and from testing:

1. **No deposit code.** The Console funds deployments from credits
   automatically. Card auto-reload is a separate opt-in wallet setting. The old
   "deposit ignored" complaint is historical and is out of the issue draft.
2. **`boot_id` plus `.boots`, not `/proc/sys/kernel/random/boot_id`.** The
   container's boot id is the host's and does not change. The agent makes a
   random id each start, and keeps an exact counter when `/w` persists.
3. **Responses are not capped at 1 MB.** Only request bodies are. Downloads and
   logs are chunked because requests are dropped around 60 s, not because of a
   response cap.
4. **No `secretEnv` assumption.** The SDL has no secret field today; the token
   is plain env and the provider is trusted.
5. **The JWT endpoint is reachable.** `POST /v1/create-jwt-token` is on the
   Console API. Only the provider endpoints it is meant for are unreachable.
6. **`gc` is registry-only and needs `--yes`.** It never closes a stranger's
   deployment.
7. **Start deadlines are 10 min CPU and 20 min GPU**, both configurable.
8. **`--require-pilot` is opt-in**, because a general library should not refuse
   a $2 run by policy.
