# Spec: agent compute on Akash (proposed name "agentgpu", see section 18)

A handoff for a new session. It covers what to build, why, and everything learned so far from running real GPU work on Akash
from agent sessions. The prototype lives in `.claude/skills/akash-gpu/` in this repo (`akash.py`, `box_server.py`, `SKILL.md`, `GAPS.md`).
Read those first; this spec turns them into a product.

---

## 1. Goal

Give people and AI agents a way to run compute jobs (training runs, evals, batch inference, data processing) on cheap
decentralized GPUs, with the ease of Modal or RunPod:

```bash
skygpu run --gpu a100 --max-usd-hr 1 --hours 3 --persist 50Gi \
  --put data.tgz --get out/ -- python train.py --epochs 40
```

One command: find a GPU under the price cap, upload inputs, run, survive restarts, download outputs, shut down, report the cost.
It's also available as a Python library and an MCP server, so agents (Claude Code, Cursor, Codex) can use it as a tool.

**Positioning:** "the cheapest way to run experiments, built for agents". It isn't a Modal clone for latency-sensitive serving.

### Is Akash actually cheaper and better?

- **Cheaper: yes.** We leased A100s at about $0.50/h and $1.56/h, and CPU at about $0.001/h. From memory (check before quoting), RunPod
  A100s are about $1.2 to $1.9/h, and Modal's are around $2.5/h and up.
- **Better: only in some ways.** It's permissionless, there's no lock-in, there's lots of supply variety, and you pay only for the lease.
- **Worse:**
  - cold start takes minutes, not seconds
  - supply changes by the minute
  - some providers restart containers with no reason given
  - there's no official logs or files API on port 443
  - prices are in a token per block

  The product's job is to hide all of that. Users who fit: batch jobs that can tolerate a few minutes of startup and that checkpoint.

## 2. Principles

1. **Bring your own key.** Users supply their own Akash Console API key. We never hold funds or resell compute (for now).
2. **Backends are pluggable.** Akash comes first. The interface must not leak Akash concepts (SDL, dseq, uact), so RunPod or Vast can be
   added as fallbacks later.
3. **Correct cost control beats features.** A hard runtime limit, a price cap and automatic teardown are on by default. There's always a way to see what's running.
4. **Containers are disposable.** Assume any container can restart at any time. Only the persistent volume survives.
5. **Works from a sandbox.** Everything works over HTTPS on 443 only (no WebSockets, no odd ports), because agent sandboxes allow nothing else.
6. **Stdlib inside the box.** The in-container agent is one stdlib Python file, so any image with `python` and `bash` works.

## 3. Non-goals for v1

- Hosting, billing, or reselling compute
- Low-latency serving or autoscaling endpoints
- Multi-node training
- A web UI

## 4. Architecture

```
            +-------------------- user's machine / agent sandbox --------------------+
            |  CLI (skygpu)      Python lib (skygpu.Box / skygpu.run)    MCP server   |
            |        \                    |                           /             |
            |         +---------------- core -----------------------+               |
            |         | job lifecycle, price caps, failover, ledger |               |
            |         +----------------------+----------------------+               |
            |                                | Backend interface                    |
            |                 AkashBackend   |   (later: RunPodBackend, VastBackend)|
            +--------------------------------|--------------------------------------+
                                             | HTTPS 443
                  Akash Console API  <-------+-------> provider ingress (*.ingress.<provider>)
                  (deploy, bids, lease, close)                 |
                                                       container: box agent (stdlib server on :8000)
                                                       files, jobs, logs, health, /w volume
```

### Packages

```
skygpu/
  core/
    job.py            job spec, lifecycle state machine, the run() orchestration
    pricing.py        usd/h <-> backend units, caps
    ledger.py         local run log (jsonl) for cost and provider reliability
    state.py          .skygpu/ state files (mode 600), list, cleanup
  backends/
    base.py           Backend protocol
    akash.py          Console API client, SDL builder, bid selection, failover
    fake.py           local backend that runs the box agent as a subprocess (for tests)
  box/
    agent.py          the in-container server (from box_server.py)
    client.py         HTTP client for the agent: put/get chunked with sha256, run, job, wait, sh, health
  cli.py
  mcp_server.py
tests/
```

### Backend interface

```python
class Backend(Protocol):
    def quote(self, spec: BoxSpec) -> list[Offer]: ...          # bids/prices without committing (Akash: probe)
    def create(self, spec: BoxSpec, offer: Offer) -> Handle: ...  # lease and start; returns url + token
    def status(self, h: Handle) -> BoxStatus: ...               # pending/starting/running/closed + cost so far
    def close(self, h: Handle) -> None: ...
    def list_active(self) -> list[Handle]: ...                  # everything billing on this account
```

`BoxSpec` fields: `gpu_models` (list), `gpus`, `cpu`, `mem`, `disk`, `persist`, `image`, `setup`, `hours` (hard limit),
`max_usd_hr`, `deny_providers`.

`Offer` fields: `provider`, `gpu_model`, `usd_hr`, `raw` (backend-specific).

## 5. User-facing surface

### CLI

```
skygpu quote   [box opts]                  # offers, then closes; costs nothing
skygpu up NAME [box opts]                  # long-lived box
skygpu run     [box opts] [--put L[:R]]... [--get R[:L]]... [--resume] -- CMD
                                           # one-shot: up, put, run, wait, get, down; exits with the job's code
skygpu put|get|sh|logs|job|jobs|kill NAME ...
skygpu wait NAME JOB [--get R:L]... [--down]
skygpu cost NAME | status NAME | down NAME
skygpu ls                                  # everything active on the account, including boxes we didn't create (flag them)
skygpu gc                                  # close boxes past their deadline or whose local state says closed
skygpu ledger [--providers]                # past runs, cost, restart counts per provider
```

Box options: `--gpu a100,h100 --gpus 1 --cpu 8 --mem 48Gi --disk 60Gi --persist 50Gi --image ... --setup '...'
--hours 3 --max-usd-hr 1.0 --deny p1,p2 --retries 2 --start-timeout 15`.

### Python

```python
import skygpu
with skygpu.Box(gpu=["a100", "h100"], max_usd_hr=1.0, hours=3, persist="50Gi") as box:
    box.put("data.tgz")
    job = box.run("train", "python train.py", resume=True)
    job.wait(get=["out/"])                          # raises with the log tail on non-zero exit
# leaving the block always closes the box

result = skygpu.run("python train.py", gpu="a100", put=["data.tgz", "train.py"], get=["out/"], max_usd_hr=1.0)
```

### MCP server tools

`quote`, `up`, `put` (local path), `get`, `sh`, `run_job`, `job_status` (with log tail), `wait_job`, `cost`, `down`, `list_active`.
Auth comes from the Console API key in an env var. Every tool that spends money takes `max_usd_hr` and `hours`.
`up` refuses if the user's configured budget would be exceeded. This fills the gap in Akash's own MCP server, which
only accepts a wallet mnemonic and can't spend a credit-card funded Console balance.

## 6. Job lifecycle

```
quote -> lease -> starting -> ready -> running -> (finished | failed | lost) -> collected -> closed
            \-> no_bid (close, error)
                      \-> start_timeout (close, deny provider, retry next offer)
                                  \-> restarted (boot id changed) -> resumed | lost
```

Rules:
- Every path ends in `closed` unless the user asked to keep the box. `run` and the Python context manager close the box in `finally`,
  and on SIGINT and SIGTERM.
- The exit code comes from the job process and is written to disk by a wrapper (`echo $? > jobs/NAME.exit`). Never parse log markers.
- The `wait` exit codes are: the job's own code, 3 = lost to a restart, 4 = box unreachable for N minutes.
- Downloads happen before teardown, and partial outputs are fetched even when the job fails.

## 7. The in-container agent (box agent)

Start from `box_server.py`. It's tested.

- Stdlib `ThreadingHTTPServer` on port 8000. The SDL exposes it as port 80 with global ingress, which gives a real HTTPS hostname on 443.
- Every request needs `X-Box-Token`, a random 32-hex token generated per box. Wrong token: 403. Paths are confined to ROOT (`/w`).
- Endpoints:

  | Method | Path | Purpose |
  |---|---|---|
  | GET | `/health` | ok, `boot_id`, `boots`, `uptime`, gpu via `nvidia-smi` |
  | GET | `/f/<path>?offset&len` | read a byte range |
  | PUT | `/f/<path>?offset&total` | `pwrite`, so 1 MB chunks can go in parallel |
  | GET | `/stat`, `/sha`, `/ls` | file info, checksum, listing |
  | POST | `/run {name,cmd,resume}` | metadata in `jobs/NAME.json`, log in `jobs/NAME.log`, exit code in `jobs/NAME.exit` |
  | GET | `/job/NAME?tail` and `/jobs` | job status and log tail |
  | POST | `/kill/NAME` | writes exit -15 first, so a killed job isn't resumed |
  | POST | `/sh {cmd,timeout}` | short commands under about 50 s |
  | POST | `/rm/<path>` | delete |

- On boot: increment `/w/.boots`, make a new `boot_id`, and restart every job with `resume=true` that has no exit file.
- Shipped inside the SDL as base64 (`echo ... | base64 -d > /w/box_server.py && exec python /w/box_server.py`), so no
  custom image is needed. The SDL is about 15 KB with it inlined, which is fine.
- **To add:**
  - a `/logs` stream substitute: poll the tail by byte offset
  - a directory get (tar stream in ranges)
  - output validation hooks (optional user command run after the job, which must exit 0)
  - an idle self-shutdown signal: the agent can't close the lease itself, so the client's `gc` and the runtime limit do that

## 8. Akash backend: everything we learned

### Auth

- Console API base: `https://console-api.akash.network/v1`. Header `x-api-key: <key>`. Managed wallet (credit card, ACT).
- **Always send a `User-Agent`.** Without one, Cloudflare returns 403 "error code: 1010", which looks like a bad key.
- The chain CLI and Akash's own MCP server need a wallet mnemonic and **can't** spend a Console managed-wallet balance.
- In Claude Code cloud sessions, have the user save the key through the credential mechanism (host `console-api.akash.network`,
  header `x-api-key`), so it never appears in chat. Never commit keys and never put them in an SDL. The provider can read the SDL env.

### Endpoints we used

| Call | Purpose |
|---|---|
| `POST /deployments {data:{sdl, runtimeLimitHours}}` | returns `dseq`. `runtimeLimitHours` is the most reliable stop |
| `GET /bids?dseq=` | list of `{bid:{id:{provider,gseq,oseq}, price:{amount}, resources_offer:[...gpu attributes...]}}` |
| `POST /leases {leases:[{dseq,gseq,oseq,provider}]}` | can answer "provider did not respond" while the lease exists, so always re-check status |
| `GET /deployments/{dseq}` | `leases[].status.services.<svc>.uris` (ingress host), `escrow_account.state.{funds,deposits,transferred}` |
| `DELETE /deployments/{dseq}` | close; unspent deposit is refunded |
| `GET /deployments?limit=` | list; filter `deployment.state == active` |
| `GET /providers/{addr}` | `hostUri` |
| `POST /create-jwt-token` | JWT for the provider gateway (used by `akt console`) |

### SDL template that works

```yaml
version: "2.0"
services:
  box:
    image: pytorch/pytorch:2.5.1-cuda12.4-cudnn9-runtime
    command: [bash, -c]
    args: ["mkdir -p /w && cd /w && echo <b64 agent> | base64 -d > /w/box_server.py && <setup> ; exec python /w/box_server.py"]
    env: [BOX_TOKEN=<random>, BOX_PORT=8000]
    expose:
      - port: 8000
        as: 80
        to: [{global: true}]
    params:                      # only with a persistent volume
      storage:
        data: {mount: /w}
profiles:
  compute:
    box:
      resources:
        cpu: {units: 8}
        memory: {size: 48Gi}
        storage:
          - size: 60Gi
          - name: data
            size: 50Gi
            attributes: {persistent: true, class: beta3}
        gpu:
          units: 1
          attributes:
            vendor:
              nvidia:
                - model: a100
                - model: h100
  placement:
    dcloud:
      pricing:
        box: {denom: uact, amount: 100000}
deployment:
  box:
    dcloud: {profile: box, count: 1}
```

Schema notes:
- The denom is `uact`, not the old `uakt`.
- Storage is a list once there's more than one volume.
- Use `command` plus `args`, not `cmd`.
- A CPU-only box omits `gpu`.
- Images must be `linux/amd64`. Build with `--platform linux/amd64` on Apple Silicon, or you get `no match for platform in manifest`.
- Exposed ports **can't be changed** on a live deployment (`deployment_resources_changed`), so redeploy instead.

### Pricing

- Bids are in uact per block. Use `usd_hr = uact_per_block * 3600 / 7.5 / 1e6 * usd_per_act`, with about 7.5 s blocks and 1 ACT ≈ $1,
  calibrated against escrow on 2026-12-08. Make both values configurable, and recalibrate from escrow `transferred` over time.
- Observed prices: A100 at 1052 uact/block (about $0.50/h) and 3241 (about $1.56/h); H100 at 5330 (about $2.56/h); CPU 1 core/1 GiB at 3 to 12.
- The owner deposit is always 0.5 ACT, topped up from the Console balance. A requested deposit is ignored.
  The balance lags, so for cost so far use price × elapsed time, and cross-check against escrow `transferred`.
- One report: HTTP 402 "insufficient funds" while the Console showed $122 available. Surface this error clearly.

### Bids and providers

- Wait about 60 to 90 s for bids. CPU requests get 8 to 10 bids; GPU requests get a handful, and supply changes by the minute.
- Always pin GPU models. "Any GPU, cheapest bid" put a 22 GB model on an 8 GB RTX 3060 Ti once. Parse the GPU model (and memory if
  present) from `resources_offer[].resources.gpu.attributes[].key`.
- Big requests (48 GiB RAM, 120 GiB disk) got no bids, or only bids from bad providers.
- Keep a deny list and **never fall back to it**, even if only denied providers bid.
- Persistent storage (`class: beta3`) narrows the set of providers, but CPU still got 8 bids.
- Providers whose names we've seen: jjozzietech.com.au (good for CPU); overclock (Houston, WDC) and siamaidol (SG) showed repeated
  pod restarts on H100/A100 in one project. Treat this as anecdotal and let the ledger decide.

### Networking

- Only the ingress works from a 443-only sandbox: `https://<random>.ingress.<provider-domain>` with a real certificate.
  Provider port 8443, NodePort forwards and WebSockets (logs, shell in `akt console`) are unreachable.
- Ingress limits: request bodies about 1 MB by default (so upload in 1 MB chunks), and requests dropped after about 60 s (so long work goes in background jobs).
- While the image pulls, the ingress returns 503 or 404, which is indistinguishable from a dead provider. Use a start deadline
  (default 15 min), then close, deny and retry. Big CUDA images take minutes to pull.

### Reliability evidence (from other projects, same account owner)

- Container lifetimes of 39, 36, 4.7, 4.5, 4 and 30 minutes, then 18 restarts in about 45 min (minimum 4.4 min).
- Events showed only Killing, BackOff and StatefulSet delete/create. There was no OOM, eviction or probe failure. An idle sleep loop was killed too.
- A restart re-downloaded 35 GB and wiped `/out`, with no traceback. The only signal was a status file getting shorter.
- Hence: persistent volume, resumable jobs, boot id detection, and a ledger that counts restarts per provider.

### Things only Akash can fix (drafted as issues in `akash-issues-draft.md`)

- kill reasons and container events for tenants
- the deposit being ignored and the 402 error with funds available
- logs, events, readiness and files over the REST API on 443
- Console-key support in the official MCP server
- docs gaps

Shell exec over REST is in progress upstream: akash-network/console#3079, PR #3097. When it lands, use it for `sh` as a fallback.

## 9. Cost controls (defaults)

- `--hours` is required (default 3) and becomes `runtimeLimitHours`.
- `--max-usd-hr` is required (default 1.0). Bids above it are never taken.
- Optional global budget in `~/.config/skygpu/config.toml` (`budget_usd_per_day`). `up` refuses if the estimate would exceed it.
- `run` and the context manager always close the box. `ls` shows everything active on the account. `gc` closes anything past its deadline.
- After any teardown, check `ls` before telling the user nothing is running.
- A test pattern that worked, from another project: "$0 probe before leasing" and "budget over $1 needs a finished pilot with a measured cost".

## 10. Run ledger (reliability data)

Append one JSON line per box to `~/.local/share/skygpu/ledger.jsonl`:

```json
{"id":"...", "backend":"akash", "provider":"akash1...", "gpu":"a100", "usd_hr":0.50, "created":..., "ready_after_s":140,
 "restarts":0, "start_failed":false, "closed":..., "est_cost_usd":1.23, "escrow_transferred_act":1.19, "exit":0}
```

`skygpu ledger --providers` ranks providers by start success, restarts per hour and real $/h. Later, with opt-in, the ledger could be pooled across
users for shared provider scores. That's the long-term edge over a plain client.

## 11. Security

- The box token only guards the box. The provider can read everything in the container and in the SDL. Warn before uploading private data.
- Keys are only read from the environment or a credential store. State files are mode 600. `.skygpu/` goes in `.gitignore`.
- Path confinement in the agent. No shell on unauthenticated routes.

## 12. Testing

- **Unit:** SDL builder (snapshot), bid parsing, price math, deny and cap selection, state files.
- **Fake backend:** runs the box agent as a local subprocess. Test put/get (sizes 0, 1 byte, 1 MB±1, 3.5 MB) with checksums,
  jobs, kill, the resumable restart (kill server and jobs mid-run, restart, the job resumes from its checkpoint), lost job (exit 3), the job's own exit
  code, path escape blocked, bad token gives 403. All of this already passed against the prototype.
- **Live smoke (gated by env var, costs fractions of a cent):** CPU box `--gpus 0 --image python:3.12-slim --cpu 1 --mem 1Gi --disk 2Gi
  --persist 1Gi --hours 1 --max-usd-hr 0.05`, then quote, up, put 3 MB, run resume, wait `--get --down`, ls. Passed on 2026-12-08.
- **Live GPU (manual, a few dollars max):** one tiny training run on an A100, before any release.

## 13. Milestones

1. **M1, library and CLI.** Port the prototype into the package layout. Add the Backend interface, Akash and fake backends, `run`
   one-shot, ledger, `gc`, config budget. Tests as above. Published on PyPI.
2. **M2, MCP server.** The tools in section 5, with budget enforcement. Docs for adding it to Claude Code, Cursor and Codex.
3. **M3, polish.** Directory get as tar, log follow by offset, output validation hook, `--image` presets (torch, jax, plain),
   warm image hints (prefer providers that recently pulled the image, if this can be detected).
4. **M4, second backend** (RunPod or Vast) for fallback when Akash has no acceptable bid.
5. **Later.** Opt-in shared provider scores. Apply for an Akash community pool grant once M2 ships.

## 14. Open questions

- The name. Check PyPI and GitHub for availability.
- License: MIT or Apache-2.0 (Akash's console repo is Apache-2.0).
- Should `run` default to `--persist`? It's safer, but gets fewer bids. Proposed: on for GPU jobs over 30 min, off for CPU.
- Is there a Console API endpoint for provider uptime or audited attributes, to use in bid selection?
- Does the Console API expose lease events anywhere? Check the OpenAPI spec at console-api.akash.network/v1/doc or a similar path.

## 15. Prompt for the new session

> Build the project specified in SPEC-akash-agent-compute.md in a new private repo [NAME], attached to this session.
> Start from .claude/skills/akash-gpu/ in rahman-gpt (akash.py, box_server.py, SKILL.md, GAPS.md), which is a tested prototype.
> Do M1 first, with the fake backend tests, then a live CPU smoke test with my Akash key (saved as a credential for
> console-api.akash.network, header x-api-key). Keep spend under $1 without asking me. No Claude attribution in code or docs,
> no em dashes, short humane lowercase comments.

## 16. Sources

- Akash 2026 roadmap: https://akash.network/roadmap/2026
- Shell exec over REST: https://github.com/akash-network/console/issues/3079
- AEP-70 (Console API JWT): https://akash.network/roadmap/aep-70/
- `akt console` CLI docs: https://akash.network/docs/developers/deployment/akt/console/
- Prototype and notes in this repo: `.claude/skills/akash-gpu/`, `akash-issues-draft.md`, `pokewars/WRITEUP.md` (Akash section)

## 17. Landscape (researched 2026-12-08) and the UX bar

### How people get agents to use compute today

| Option | What the agent gets | Notes |
|---|---|---|
| Modal Sandboxes | create, exec, files, GPU sandboxes (H100 about $3.95/h) | the polished option; GPU sandboxes reportedly need gVisor and can be preempted |
| E2B, Daytona | fast CPU sandboxes (cold start of about 100 to 500 ms) | E2B has no GPUs; Daytona's GPU support is unclear |
| RunPod | official MCP server (about 33 to 50 tools), Claude Code plugin with browser sign-in, agent knowledge base, GPU availability and pricing, spend history | closest to "agent rents a GPU"; data should live on network volumes, because a stopped pod can lose its GPU |
| Vast.ai | agent skill wrapping their CLI, `llms.txt`, an agent auth guide, OpenAPI | cheap marketplace like Akash, already agent-ready |
| Spheron | hosted MCP endpoint, the agent gets a full GPU VM with sudo, jobs up to 24 h | persistent VM, not a sandbox |
| SkyPilot | agent skill: writes task YAML, launches on 20+ clouds (incl. RunPod, Lambda, k8s, Slurm), autostop, managed jobs with preemption recovery, fan-out | the strongest "agent runs experiments" story: about 910 experiments in 8 h on 16 GPUs (Karpathy autoresearch) |
| W&B MCP, Trackio | the agent reads runs and metrics; Trackio is local-first and has an MCP server | visibility layer, no compute |
| Akash | Console API, `akt console`; "Akash Agents" (Q1 2026) deploys agents like OpenClaw or Hermes *onto* Akash | nothing that lets an agent *use* Akash compute well; no Console-key MCP. This is the gap |

The common experiment loop (autoresearch, AI Scientist, AIDE): the agent edits code, runs a fixed time-budget job,
reads one metric, keeps or reverts, and repeats. The scaled version fans out many jobs in parallel under a budget.

### Our UX bar

1. **Install and sign-in in one step.**
   - `pip install skygpu && skygpu login`: opens the Console API key page, stores the key in the OS keychain, runs `doctor`.
   - A Claude Code plugin or skill that installs with one command.
   - `doctor` checks key, balance, network (443 only is fine), a CPU smoke test, and prints exactly what's wrong.
2. **One verb for the common case.**
   - `skygpu run --budget 2usd --time 30m -- python train.py`. The user states money and time; we pick the GPU, provider and hours.
3. **Fan-out as a first-class feature.**
   - `skygpu sweep --budget 10usd --parallel 4 -- python train.py --lr {1e-3,3e-4}`, which matches the autoresearch pattern.
   - Results come back as one table: config, metric, cost, provider, restarts.
4. **Visibility everywhere.**
   - `skygpu watch`: a live board with one row per box. Columns: provider, GPU, $/h, $ so far, uptime, restarts, job state,
     GPU utilisation, last log line.
   - `skygpu ui`: the same board as a local web page, with log tails and metric charts.
   - A Claude Code status-line snippet: "2 boxes, $0.83 so far, train 63%".
   - A push or desktop notification on finish, failure, restart, and budget at 80%.
5. **Metrics without setup.**
   - Any line printed as `METRIC key=value step=n` is parsed and stored, so `skygpu metrics RUN` shows curves.
   - Optional mirroring to Trackio or W&B.
   - MCP `job_status` returns the latest metrics, so the agent decides from numbers, not log scraping.
6. **Money is always visible and capped.**
   - Session and daily budgets.
   - The spend so far appears in every command's output.
   - An idle-GPU guard: 0% utilisation for 10 min sends a warning, then stops the box.
   - An end-of-run receipt: provider, GPU, hours, $, restarts, outputs.
7. **Reliability shown, not hidden.**
   - Messages like "provider restarted the box twice, resumed from step 1200".
   - Outputs sync off the box every few minutes, so partial results are safe.
   - `skygpu ledger --providers` shows which providers to trust.
8. **Built for agents.**
   - MCP tools return compact JSON, and every error comes with a `next:` hint.
   - Ship an `llms.txt` and a skill that teaches the experiment loop and the habits from section 9.
   - Commands are idempotent and box names stable, so a retried tool call never rents twice.
9. **Presets.**
   - `--preset torch|hf-train|vllm-eval|jax` picks the image, setup, disk and sensible GPUs. The SDL stays hidden unless the user asks.

### Positioning against the field

- **Price.** Akash A100s at about $0.50 to $1.56/h, against Modal's H100 sandbox at about $3.95/h and RunPod's typical rates.
- **Safety.** Restarts and flaky providers are handled for you, and budgets are enforced.
- **Visibility.** Better than raw marketplaces.
- **Later: a SkyPilot integration.** SkyPilot needs exec and SSH-like access to nodes, which Akash only gets once
  console#3079 lands. Building our own tool now and adding an Akash backend to SkyPilot later puts Akash in front of their user base.

Sources: modal.com/resources/best-serverless-sandboxes-ai-code-execution, spheron.network/blog/best-ai-agent-sandboxes-in-2026-e2b-daytona-modal-and-gpu-sa,
runpod.io/blog/whats-new-runpod-agents-november-2026, github.com/runpod/runpod-mcp, docs.skypilot.co/en/stable/getting-started/skill.html,
blog.skypilot.co/scaling-autoresearch, docs.vast.ai/guides/get-started/agents, huggingface.co/docs/trackio (MCP server),
akash.network/blog/akash-network-q1-2026-report, beam.cloud/blog/e2b-vs-daytona, upstash.com/blog/ai-agent-sandbox-providers-compared-2026

## 18. Decisions (2026-12-08)

### Accounts and money

- **Today on Akash:**
  - sign up at console.akash.network (GitHub, Google or email)
  - card for verification
  - a small trial credit; the docs disagree on the amount, and it's CPU only
  - top up by card for GPUs
  - create an API key
- **v1 (bring your own key), made painless:**
  - `agentgpu login` deep-links to sign-up, then to the API key page, stores the key in the keychain and runs `doctor`
  - `doctor` shows the balance and gives a one-line "top up here" link when it's too low for the requested job
  - the web UI shows the same
- **v2 (managed credits), once there are users:**
  - users sign in to us (GitHub or Google) and buy prepaid credits through Stripe
  - we run jobs through our own Akash Console account, with budgets per user and a markup of about 15 to 25%. That's still far below Modal and RunPod.
  - This is the best UX: one account, one bill, free starter credit. It means taking on payments, abuse (crypto mining on GPUs),
    support, and float.
  - Gate GPU access behind a verified card and starter limits.
  - Watch AEP-94 (orgs and projects), which may later give real sub-accounts.
- **Ask Akash** for promo credits or a referral programme for our users, alongside the grant application.

### Interfaces: one core, thin layers

- **CLI.** Works in every agent sandbox and terminal; coding agents use CLIs well.
- **Skill.** `SKILL.md` works across Claude Code, Codex and Gemini CLI. It teaches the experiment loop and our habits.
- **MCP server.** Local stdio for bring-your-own-key. In v2, a hosted remote MCP with OAuth browser sign-in, like RunPod's.
- **Plugins.** A Claude Code plugin, a Codex plugin and a Gemini extension, each bundling the skill and the MCP.
- **Docs for agents.** `llms.txt` and an agent quickstart at the docs site.

### Web GUI (for humans; agents stay primary)

- Plain static HTML and vanilla JS, no build step.
- `agentgpu ui` serves it on localhost, and it talks to a tiny local API in the CLI, which holds the key. The key never reaches the browser.
- Pages:
  - Boxes: live, with provider, GPU, $/h, $ so far, uptime, restarts, status, and a close button
  - Jobs: state, log tail by offset, metric charts from `METRIC` lines
  - Spend: today, total, by provider, budget bar
  - New job: preset, GPU, budget, time, command, files
  - Providers: ledger ranking
- In v2 the same page is hosted at the domain, backed by our API.

### Name

Proposed: **agentgpu**. It says what it is before anyone clicks.

| Name | Status on 2026-12-08 |
|---|---|
| agentgpu.ai, agentgpu.io, agentgpu.run, agentgpu.sh | free per registry lookups (RDAP) |
| agentgpu.com, agentgpu.dev | registered |
| `agentgpu` on PyPI and npm | free |

Check price and premium status at a registrar before buying.

Alternatives:
- **spotgpu:** .dev, .io, .run and .sh free; PyPI free. It suggests preemptible pricing.
- **cheapgpu:** .run and .sh free; PyPI free. Clear, but sounds low quality.
- **gpurun** and **rungpu:** PyPI names already taken.
- **skygpu:** skygpu.com is registered, and the name is close to SkyPilot's. Avoid it.

## 19. Update: Console API capabilities, onboarding and the name (2026-12-08, later)

### What the Console API can do (from its OpenAPI spec at https://console-api.akash.network/v1/doc, 163 paths)

Works with an API key, so our GUI or agent can drive it:

| Endpoint | What it gives us |
|---|---|
| `GET /v1/wallet-balances` | balance, deposit grants, escrow of each active deployment |
| `GET /v1/usage/history`, `/v1/usage/history/stats` | spend history (for the Spend page) |
| `GET/POST/PUT /v1/wallet-settings` | **auto-reload**: charge the saved card when the balance hits a threshold (min $10, amount min $25), or a "prediction" mode that covers 7 days of projected spend. This is how the GUI tops up the account after the first payment. |
| `GET/PATCH /v1/deployment-settings/{userId}/{dseq}` | per-deployment escrow auto top-up |
| `GET /v1/deployment-funding-config` | `targetRunwayHours: 48`, `balanceHeadroomUsd: 5`, `defaultDepositUsd: 0.5`. This explains the "always 0.5 deposit" |
| `GET /v1/referral`, `GET /v1/referral-codes/{code}` | referral trial credits. Our sign-up link can carry a referral code |
| `GET /v1/trial-gpu-availability` | the trial **can** use some GPUs. Seen: V100 ×68, RTX 3060 Ti ×12, RTX 4000 Ada ×5, T4, P40 and more. So a free first GPU job is possible |
| `GET /v1/api-keys` | list the user's keys |
| `/v1/user/markAgentSetupCopied` | the Console now has its own "agent setup" snippet. Worth looking at in the Console UI |

Needs a browser session (Bearer only), so it stays in the Akash Console:

- sign-up
- adding a card and the first payment (no payment endpoint in the public spec)
- creating API keys (`POST /v1/api-keys`)
- creating organizations (`POST /v1/organizations`, which do exist now: team orgs with their own wallet)

### Onboarding, bring-your-own-account mode

This is about a 3-minute detour, done once:

1. On our site: "Sign up on Akash (free trial credit)". This links to the Console with our referral code.
2. The user adds a card in the Console and creates an API key.
3. They paste the key into our web page or into `barge login`. It's stored in the OS keychain locally, or encrypted server-side in hosted mode.
4. From then on everything happens in our GUI and agent tools: jobs, logs, spend, and auto-reload settings (top-ups happen automatically).

### Onboarding, managed mode (best UX, later)

- Sign in with GitHub, get a small free credit, pay with Stripe on our site.
- Everything happens in our GUI, and jobs run on our Akash account or organizations.
- Prepaid only. GPU access needs a verified card and new-account limits.

### First-user flow (the website)

```
landing page (price comparison vs Modal and RunPod, a 20-second demo video)
  -> connect Akash (bring your own key) or sign in (managed)
  -> "Add to your agent": one copy-paste line for Claude Code, Codex, Cursor (plugin or MCP plus skill)
  -> the agent runs a first example job on a free trial GPU (V100 or T4)
  -> the user watches it live on the dashboard: box, logs, metrics, cost so far, receipt
```

### Name: replaces "agentgpu"

Real one-word names (kiln, barge, ferry, harbor...) are all taken on .com, .ai and .dev.
Modal and RunPod show the pattern: a credible word, with or without a prefix.

Pick: **Barge.** Cheap bulk freight for compute. The CLI reads naturally (`barge run -- python train.py`).

| Asset | Status |
|---|---|
| runbarge.com, .io, .ai, .dev | all free (the RunPod pattern) |
| barge.run, barge.sh | free (short vanity domain) |
| bargelabs.com | free |
| pip `runbarge` or `bargelabs` | free (`barge` itself is taken on PyPI; the CLI command can still be `barge`) |

Runners-up:
- **Lowtide:** lowtide.run is free, and lowtidelabs.ai, .run and .sh are free. "Low tide" means low prices.
- **Ebbtide:** ebbtide.ai, .run and .sh are free.
- **Hullspeed:** .dev, .ai, .run and .sh are free.

Do a quick trademark search (USPTO, class 42) before buying.

## 20. Evidence from another session (vLLM serving on Akash), and what it adds

What happened: an agent tried to serve an audio model with vLLM on Akash through the Console API, from a machine that could reach forwarded ports.

New findings:

- **The Console API's non-SDL "service" shape for creating deployments silently drops `command` and `args`.**
  The container came up with the image's default command (the wrong model). Always create deployments from SDL text. Barge already does.
- **Cloudflare error 1010 hit Python's urllib (default User-Agent), while curl worked.** This confirms the User-Agent rule.
- **The cost of being blind.** With no logs endpoint, each fix to a serving flag (`--trust-remote-code`, `--enforce-eager`, a bad
  `HF_TOKEN=none`) meant a full redeploy and a 20 to 30 minute wait.
  - The agent couldn't tell "image still pulling" from "vLLM crash-looping". It tore down a pod that may have been healthy, and cycled
    four providers.
  - It ended up building its own log sidecar, which is the same idea as our box server.
- **Image pull dominates.** 10 to 20 GB vLLM images took 15 to 30 min on a cold provider, and were fast again on a provider that had pulled the
  image before. Observed prices were 339 to 510 uact/block (about $0.20 to $0.31/h) for RTX 5000-class GPUs. ACT is pegged to USD at $1.

What Barge needs, beyond the spec:

1. **The box server is the container's main process; the workload is a job.** Never put the workload in the SDL command.
   - The box answers `/health` as soon as the image has pulled and the container starts, so "pulling" and "running" become distinguishable.
   - A crash shows up as a job exit code plus a log, within seconds.
   - Changing flags is `kill` then `run`, which takes seconds, not a redeploy.
2. **`barge serve`, for long-running servers** (vLLM, SGLang, TGI, any HTTP app):
   - starts the server as a resumable job
   - waits for its own readiness URL inside the box (for example `localhost:8001/v1/models`)
   - exposes it through the box server's reverse proxy at `/p/<port>/...`, so it stays on 443 behind the token
   - prints an OpenAI-compatible base URL plus key for the client

   An optional `--expose PORT` adds a second global ingress port, for clients that can't send the box token.
   It has to be chosen at deploy time, because ports can't change on a live deployment.
3. **Readiness phases in `up`.** Report them in order:
   1. leased
   2. URI assigned
   3. container started (box `/health` answers; image pull done)
   4. job running
   5. server ready

   Report each with elapsed time, so an agent never guesses which phase it's stuck in.
   The start deadline only covers phase 3, and should be bigger for big images.
4. **Image-aware provider choice.** Record in the ledger which providers have already pulled which image, and how long the pull took.
   Prefer providers that are warm for the image when prices are close.
5. **Recipe presets for serving.** `--preset vllm MODEL` pins a known-good vLLM image tag, sets `--trust-remote-code` and an HF cache
   on the persistent volume (so a restart doesn't download the weights again), never sets empty or "none" tokens, and sets a sensible max model length.

## 21. Verification plan: making Barge reliable by construction

### 21.0 What can be guaranteed

Akash can't be made reliable. Providers restart pods, supply hits zero, and images take 30 minutes. So "works every time" has to mean
a precise, checkable contract about Barge's own behaviour, for **every** behaviour Akash can show:

| # | Guarantee | Kind |
|---|---|---|
| G1 | **No orphan billing.** Every deployment Barge creates is eventually closed, even if the client is killed at any instruction. The runtime limit is the backstop. | liveness |
| G2 | **Never touches what it doesn't own.** Barge never closes or modifies a deployment it didn't create. | safety |
| G3 | **Money caps hold.** It never leases above `max_usd_hr`, never leases a denied provider, and never starts a run whose worst case (`max_usd_hr × hours`) exceeds the budget. | safety |
| G4 | **Never lies.** "Success" is reported only if exit code 0 was observed from the job. Every other ending maps to exactly one typed reason (no bid, start timeout, lost to restart, unreachable, job failed, budget). | safety |
| G5 | **Outputs are exact or absent.** A downloaded file either matches the box's sha256 or isn't written. Partial files never look complete. | safety |
| G6 | **Progress.** If an acceptable bid exists and a provider stays up past the start deadline, the job runs. A restart with `--resume` and a persistent volume continues the job. | liveness (under fairness) |
| G7 | **Idempotent commands.** A retried command (for example an agent's tool call repeated after a timeout) never rents a second box. | safety |

Everything below exists to prove or test G1 to G7.

### 21.1 Codebase shape: make illegal states unrepresentable

- A **pure core with an I/O shell.** All decisions (bid choice, failover, retry versus stop, budget checks, job outcome) live in pure
  functions over a `State` and `Event`, of the form `step(state, event) -> (state, [commands])`. A thin shell executes the commands against Console, the box and the clock.
  This is what makes simulation, model checking and replay possible.
- **Types:**
  - `Uact`, `Usd`, `UsdPerHour` and `Act` are distinct newtypes. Mixing units is a type error, and conversion goes through one function.
  - `OwnedDeployment` versus `ForeignDeployment`. `close()` only accepts `OwnedDeployment`, which can only be built from Barge's own registry. That's G2 in the type system.
  - `JobOutcome = Succeeded | Failed(code) | Lost | Unreachable | StartTimeout | NoBid | OverBudget`. No bare ints, no `None` meaning "probably fine".
  - `Phase = Leased | UriAssigned | ContainerStarted | JobRunning | ServerReady`, ordered, with transitions only through `step`.
  - `Deadline` values instead of raw `time.time()` arithmetic, so the clock can be injected.
- **One Console client module.** It's the only place that knows URLs, headers (User-Agent), SDL-only creation and retry policy.

### 21.2 Static analysis

- `pyright --strict` (or `mypy --strict`), `ruff`, `ruff format`.
- Import boundaries (for example `import-linter`):
  - `core` can't import `requests`, `time` or `os`
  - only `backends/akash` talks to Console
  - only `box/client` talks to the box
- Custom lint rules (small AST checks in CI):
  - every `requests` call has a `timeout=`
  - no bare `except:` and no `except BaseException` outside the top-level handler
  - no string literal `uakt`
  - no creating a deployment except through the SDL path (blocks the service shape that silently drops `command` and `args`)
  - no `print` in `core`
- Dead code and unused-export checks (`vulture`).

### 21.3 Testing

1. **Fake Akash (the simulator).** An in-process implementation of the Console API subset plus provider behaviour. Every failure we've
   seen is a switchable fault:
   - no bids, only denied bids, bids above the cap, GPU model mismatch
   - the lease call says "provider did not respond" while the lease exists, or while it doesn't
   - Console 5xx, 402 with funds, Cloudflare 1010 when the User-Agent is missing
   - the URI is late, the ingress gives 404 or 503 for N minutes, the image pull takes 30 minutes, the provider never starts the container
   - container restarts at random times, which wipe `/w` unless it's persistent, and an idle container killed anyway
   - request body over 1 MB rejected, requests over 60 s dropped, connections reset mid-transfer
   - the deployment closed by the provider, the runtime limit reached
   - foreign deployments present on the account
2. **Deterministic simulation testing (the centrepiece).** The whole client, the simulator and the real box server run on a virtual clock
   with a seeded random number generator. Each seed is one complete run with randomly scheduled faults.
   - Assert G1 to G7 after every step.
   - Run 2,000 seeds per pull request and 100,000 nightly.
   - A failing seed replays exactly, gets shrunk to a minimal fault schedule, and is added to the regression corpus.
   - Include "kill the client at step k" for every k (G1, G7).
3. **Property-based tests (Hypothesis):**
   - put and get round-trip for any size and any chunk boundary, with chunks reordered, duplicated or dropped and retried (G5)
   - the path guard rejects every escaping path (fuzz with `..`, symlinks, URL encoding, null bytes)
   - bid selection never returns a denied or over-cap bid, and is the cheapest acceptable one (G3)
   - price conversion is monotonic and round-trips
4. **Stateful model-based tests of the box server.** Random sequences of `run`, `kill`, `restart container`, `put`, `rm` and `job`, checked
   against a tiny reference model (dict of jobs, exit codes, files). Catches races like "exit file missing after restart".
5. **Contract tests against the real Console API:**
   - Validate every request Barge sends against the OpenAPI spec at `/v1/doc`, and fetch the spec in CI to detect drift.
   - A recorded live test asserts the leased manifest still contains our command and args (catches silent field dropping).
6. **Golden tests.** SDL snapshots for each preset (GPU, CPU, persistent, serve, expose). Any change has to be deliberate.
7. **Differential tests:**
   - the fake backend and the Akash backend produce the same `JobOutcome` and the same output files for the same job
   - the box client and plain `curl` download the same bytes
8. **Mutation testing** (`mutmut`) on `core` and the box server. The score must stay above a threshold, and each surviving mutant is a missing test.
9. **Live end-to-end:**
   - a CPU smoke run (fractions of a cent) on every release candidate
   - a GPU smoke run weekly
   - a nightly canary on real Akash that alerts on any failure or on API drift

### 21.4 Formal methods

- **A TLA+ model of the lifecycle** (`spec/Barge.tla`).
  - Actors: client (which can crash and restart at any point), Console, provider (bids, may never start, restarts pods), clock, runtime limit.
  - State: the owned registry, the deployments on the account (owned and foreign), leases, container boot count, job state, spend.
  - Check G1 to G4 and G7 as invariants and temporal properties with TLC, at small bounds (2 deployments, 3 providers, 3 restarts).
  - G1 is stated as `[](created(d) => <>closed(d))`, with fairness only on the runtime limit. Barge must not depend on itself surviving.
- **Trace validation.** Log simulator runs as event traces and check each one is a behaviour allowed by the TLA+ spec.
  This ties the proved model to the running code.
- **Design by contract.** Pre- and postconditions on core functions (for example `lease()` requires `offer.usd_hr <= cap and offer.provider not in deny`),
  enforced in tests and kept as cheap runtime assertions in production.
- **Z3 (optional).** Check the budget arithmetic and the conversion between uact per block and dollars per hour for overflow and rounding, under all parameter ranges.
- Lean or Coq: not worth it here.

### 21.5 Runtime: check what actually happens

- **Write-ahead registry (fixes a real G1 bug in the prototype).** Today `akash.py` saves state *after* `POST /deployments`, so a
  crash in between leaks a deployment until the runtime limit.
  - Fix: write `intent{run_id, created_at}` first.
  - Embed the `run_id` in the SDL (an env var or label).
  - On every command, reconcile: list the account, adopt deployments carrying our tag, close orphans past their intent deadline.
- **Verify-after-close.** After `DELETE`, re-read and confirm the deployment is closed before marking it closed. The prototype's failover
  path doesn't check this.
- **Idempotency.** `up NAME` and `run NAME` are keyed by name and run_id. A repeat returns the existing box instead of renting a new one (G7).
- **Exactly-once job semantics, stated honestly.** A job can run twice if the container restarts between the process exiting and its
  exit file being written. Document `--resume` as at-least-once, and require idempotent jobs.
- **Invariant checks in production:** spend so far ≤ budget; every active owned deployment has a registry entry and the other way round; the phase only moves forward.
- **Record and replay.** Every Console exchange and box exchange is stored, with secrets removed, in `~/.local/share/barge/runs/<id>/trace.jsonl`.
  `barge replay <id>` feeds it into the simulator to reproduce a user's failure locally.
- **Observability.** Structured events for each phase, with timings, feed the CLI, the web page, the ledger and the provider scores.
- **Feature flags.** New provider-selection strategies ship behind flags, and are judged by the canary and the ledger before becoming defaults.

### 21.6 The feedback loop

- **Every pull request:** types, lint, custom rules, unit and property tests, 2,000 simulator seeds, golden SDLs, plus TLC if `spec/` changed.
  This should take under 2 minutes, so agents iterate on it.
- **Nightly:** 100,000 seeds, mutation testing, an OpenAPI drift check, and the live CPU canary.
- **Hermetic:** `uv` lockfile, a pinned box server Python version, no network in unit or simulation tests.
- **Weekly:** a live GPU smoke run and an agent eval.

### 21.7 Agent judgment, kept small and evaluated

The only judgment left is the skill and MCP descriptions that teach agents to use Barge well.

- Eval suite of tasks, for example:
  - "train this toy model under $0.50"
  - "serve this model and query it"
  - "recover after the box restarts mid-run"
  - "find the cheapest A100 and tell me the price"
- Score each task on success, spend, leaks (must be zero), wall time and tool calls.
- Run N = 10 times each, with and without the skill. A skill change ships only if it doesn't regress the scores.
