# barge

Cheap, restart-tolerant GPU boxes on Akash, controlled over HTTPS on 443.

```
barge up exp1 --gpu a100,h100 --hours 3 --max-usd-hr 1.0 --persist 50Gi
barge put exp1 data.tgz
barge exec exp1 train --resume "python train.py --epochs 40"
barge wait exp1 train --get out/:/tmp/out --down
```

`up` and `run` rent a box, and both require `--max-usd-hr`. `exec`, `put`,
`get`, `files`, `sh`, `logs`, `job`, `jobs`, `kill`, `wait`, `cost`, `status` and `down`
attach to an existing box and never spend.

The command is `barge`. The PyPI distribution is `runbarge`, because `barge`
is taken there. `docs/SPEC.md` is the original spec and predates the name.

## What is verified

| Check | Status |
|---|---|
| CPU box: probe, up, put/get with sha256, job, wait with download, down, ls | passed 2026-12-08, ~$0.0002 |
| A100-SXM4-40GB: `torch.cuda` true, `nvidia-smi` clean | passed 2026-12-08, $0.0209 |
| Fake backend and job outcomes: files, restarts, lost, non-zero, 503 retries | 176 tests (1 live skipped) |
| Onboarding: doctor, env login, skill install, demo on trial V100 | demo 2m25, $0.0076 |
| Update flow: pip 0.1.5 to 0.1.6, visible installer output, pinned uv refusal | passed 2026-12-08 |
| TLC model: G1 liveness with fairness only on the runtime limit | 361 states, no error |
| Ownership simulator: crash after create, close failure, foreign deployments | 2,000 seeds in `scripts/simulate.py` |

The guarantees are G1 to G7; see `docs/GUARANTEES.md` for the code and test
behind each one.

| # | Promise |
|---|---|
| G1 | No orphan billing, even if the client dies |
| G2 | Never touches a deployment it did not create |
| G3 | Price cap, deny list and worst-case budget always hold |
| G4 | Success only on an observed exit 0; every other ending is typed |
| G5 | Outputs are exact or absent |
| G6 | Progress when a usable offer exists and a provider stays up |
| G7 | A repeated command never rents a second box |

Restart data is anecdotal until the ledger says otherwise. One account saw
container lifetimes of 39, 36, 30, 4.7, 4.5 and 4 minutes, then 18 restarts in
45 minutes, across three providers. `barge ledger --providers` is how that
claim gets tested instead of repeated.

## Install

Agent setup: `docs/setup.md`, served at https://runbarge.com/setup.md.

```bash
pipx install runbarge
barge login                     # hidden prompt; key goes to the OS keychain
barge doctor
```

For a checkout:

```bash
python3 -m pip install -e .
export AKASH_API_KEY=...        # console.akash.network -> Settings -> API Keys
```

Upgrade with `barge update`. It is not automatic: nothing installs in the
background, and an upgrade leaves the state directory and the keychain entry
alone.

```bash
barge update --check   # current and latest, installs nothing
barge update           # runs the right installer and shows its progress
barge --version
```

`barge doctor` also shows when a newer release exists, and the first command
you run in a shell session prints a one-line notice if an update is available.
The check is cached for six hours; set `BARGE_NO_UPDATE_CHECK=1` to skip it,
for example in CI or offline. Set `BARGE_SESSION_ID` if your agent multiplexes
commands and you want one notice per logical session.

`barge update` picks the installer that owns the environment: pip inside a
venv, `pipx upgrade` for pipx, or `uv tool upgrade` for uv tools. If neither
is on PATH it prints the exact command and exits non-zero.

No wallet, no mnemonic, no `provider-services`. The Console key spends the
same credit-card ACT balance the Console shows. The chain CLI and Akash's own
MCP need a mnemonic and cannot spend that balance.

## Quickstart

```bash
# What would this request cost? Opens a deployment, reads bids, closes it.
barge quote --gpu a100,h100 --hours 3 --max-usd-hr 1.0

# Print the SDL without deploying.
barge up exp1 --gpu a100 --persist 50Gi --max-usd-hr 1.0 --dry-run

# Rent, then drive it.
barge up exp1 --gpu a100,h100 --hours 3 --max-usd-hr 1.0 --persist 50Gi \
  --setup 'pip install -q pandas timm'
barge put exp1 data.tgz
barge put exp1 train.py
barge sh  exp1 'tar xzf data.tgz && nvidia-smi'
barge exec exp1 train --resume 'python train.py --epochs 40'
barge job exp1 train
barge logs exp1 train --tail 6000
barge cost exp1
barge wait exp1 train --every 120 --get out/:/tmp/out --down
barge ls
```

One command, one box:

```bash
barge run --gpu a100 --max-usd-hr 0.6 --hours 1 \
  --put train.py --get out/:/tmp/out -- python train.py
```

CPU smoke, fractions of a cent:

```bash
barge up cpu1 --gpus 0 --image python:3.12-slim --cpu 1 --mem 1Gi --disk 2Gi \
  --persist 1Gi --hours 1 --max-usd-hr 0.05
```

Box options: `--gpu a100,h100` (comma list, or `any`), `--gpus`, `--cpu`,
`--mem`, `--disk`, `--persist`, `--image`, `--setup`, `--hours`,
`--max-usd-hr`, `--max-uact`, `--deny`, `--retries`, `--start-timeout`,
`--budget`, `--require-pilot`.

## Python

```python
import barge

with barge.Box(gpu=["a100", "h100"], max_usd_hr=1.0, hours=3,
                persist="50Gi") as box:
    box.put("data.tgz")
    job = box.run("train", "python train.py", resume=True)
    job.wait(get=["out/"])          # raises the job's code on failure

result = barge.run("python train.py", gpu="a100", put=["train.py"],
                    get=["out/"], max_usd_hr=1.0)
print(result.exit, result.cost_usd)
```

Leaving the block always closes the box. `Box.open` / `Box.close` are the
non-context form. `Box.attach(name)` reattaches to a state file without renting.

## MCP

```bash
barge mcp
```

```json
{
  "mcpServers": {
    "barge": {
      "command": "barge",
      "args": ["mcp"],
      "env": {"AKASH_API_KEY": "..."}
    }
  }
}
```

Tools: `quote`, `up`, `put`, `get`, `sh`, `run_job`, `job_status`,
`wait_job`, `cost`, `down`, `list_active`.

## Price comparison

Barge does not own or price compute. These are observed bids and public list
prices.

| GPU | Akash avg. | RunPod Community | RunPod Secure | Modal |
|---|---|---|---|---|
| A100 40GB | 0.57 | not listed | not listed | 2.19 |
| A100 80GB | 1.67 | 1.19 to 1.39 | 2.09 to 2.19 | 2.69 |
| H100 80GB | 2.73 | 1.99 to 2.69 | 2.89 to 4.39 | 4.29 |
| RTX 4090 | 0.34 | 0.34 | 0.89 | not listed |

Sources, all 2026-12-08: https://akash.network/pricing/gpus (average of
recent bids), https://www.runpod.io/pricing (PCIe to SXM), https://modal.com/pricing
(per-second task rate × 3600). Barge takes the cheapest bid under the cap; an
A100 leased at 0.507 on 2026-12-08.

Akash prices move by the minute. Always run `barge quote` and set a cap.

## Examples

Train one model:

```bash
barge up exp1 --gpu a100 --hours 2 --max-usd-hr 0.8 --persist 20Gi
barge put exp1 train.py
barge exec exp1 train --resume "python train.py --epochs 3"
barge wait exp1 train --every 60 --get out/:./out --down
```

Sweep on one box:

```bash
for lr in 1e-3 3e-4 1e-4; do
  barge exec exp1 "lr_$lr" "python train.py --lr $lr --out out/$lr.json"
done
barge jobs exp1
barge wait exp1 "lr_3e-4" --get out/3e-4.json:./3e-4.json
```

Serve on localhost inside the box on a port other than 8000: the box agent owns
8000. There is still no public proxy to a second port, so clients must run
inside the box too.

```bash
barge exec exp1 serve --resume "vllm serve org/model --port 8081"
barge job exp1 serve
barge sh exp1 'curl -sf localhost:8081/health && echo up'
barge exec exp1 eval 'python client.py --base http://localhost:8081'
barge kill exp1 serve
barge down exp1
```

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
- **Write-ahead before rent.** `intents/RUN_ID.json` is written before
  `POST /deployments`, and the SDL carries `BARGE_RUN_ID=<installation>:<run>`.
  A crash between the two leaves a tagged deployment that the next `up`, `run`
  or `gc` closes once the intent deadline passes. `quote` writes the same
  intent, so a quote that dies before closing is reaped too.
- **Tracked at deploy time.** The box record is written as soon as the
  deployment exists, so `ls` shows `starting` instead of calling your own box
  untracked while it waits for ingress.
- **Installation-scoped cleanup.** Each install has its own ID. Cleanup only
  closes its own tags after the deadline and only reports other installations'
  boxes. Two machines can share one Akash account safely.
- **Close is verified.** `DELETE` is followed by a read until the deployment
  says `closed`; a failed close is an error, not a success.
- **Owned only.** `Backend.close` accepts an `OwnedDeployment`, which is built
  from Barge's own registry. A foreign deployment is never closeable.
- **Atomic files.** Uploads land in `/w/x.barge-part` and are renamed to `x`
  only after `/commit` verifies the sha256. Downloads land in `local.part`
  and are renamed only after the same check.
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
| `--max-usd-hr` | Required on `up` and `run`; bids above it are never taken; the SDL ceiling enforces it |
| `--max-uact` | Optional explicit SDL ceiling; otherwise derived from `--max-usd-hr` |
| `--budget` | Total USD cap for this box; refuses if `max_usd_hr × hours` exceeds it |
| `budget_usd_per_day` | Optional in `~/.config/barge/config.toml`; `up` refuses over the worst case |
| `--require-pilot` | Optional policy: a run over $1 needs a finished <=$1 pilot in the ledger |
| `gc` | Reports orphans and stale tracked boxes; closes only with `--yes` |
| `ls` | Shows untracked active deployments separately; never touches them |

`gc` does not close deployments barge did not create. An account can hold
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
barge ledger --providers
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
  mode 600. `.barge/` is in `.gitignore`.
- Paths are confined to `/w`; `..` and absolute escapes are rejected.
- There is no unauthenticated route, not even `/health`.

## Tests

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

The fake backend runs the real agent as a subprocess: 0 B to 3.5 MB round
trips with checksums, job exit codes, kill, lost job, a restart that changes
`boot_id` and increments `boots`, and a resumable job relaunched after restart.
`tests/test_guarantees.py` covers G1 to G7, including a 200-seed simulator.

```bash
PYTHONPATH=src python3 scripts/simulate.py --seeds 2000
```

## Not built yet

- TLC runs in CI; the local run is 361 distinct states with no error.
- 100,000-seed nightly, mutation testing and the live canary are wired in
  `.github/workflows/ci.yml` but not observed running here.
- OpenAPI drift is a script (`scripts/openapi_check.py`), not a scheduled job
  yet.
- `barge replay` and trace capture are not implemented.
- M3: log follow by byte offset across calls, output validation hook, more
  image presets, warm-image provider hints.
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
