# barge

Cheap, restart-tolerant GPU boxes on Akash, controlled over HTTPS on port 443.

Live docs: https://runbarge.com/docs/ · Agent markdown: https://runbarge.com/docs.md · Agent skill: https://runbarge.com/SKILL.md · PyPI: https://pypi.org/project/runbarge/

```bash
barge init
barge up exp1 --gpu a100:80Gi --preset pytorch --hours 3 --max-usd-hr 1.0 --budget 2.50 --persist 50Gi
barge put exp1 data.tgz
barge exec exp1 train --resume "python train.py --epochs 40"
barge wait exp1 train --get out/:./out --down
barge canary --json
```

`up` and `run` rent a box, and both require `--max-usd-hr` (always pass `--hours`, prefer `--budget`). `exec`, `put`, `get`, `files`, `sh`, `logs`, `job`, `jobs`, `kill`, `wait`, `cost`, `status`, `receipt`, `down`, `ls`, `canary`, `gc`, `ledger`, and `doctor` attach or read and never rent a box.

The CLI is `barge`. The PyPI distribution is `runbarge` (`0.2.1`).

## Install

Paste this into Claude Code, Codex, Cursor, or OpenCode:

```text
set up https://runbarge.com/setup.md
```

Or install directly (macOS, Linux, or WSL; native Windows is not supported):

```bash
pipx install runbarge           # or: uv tool install runbarge
barge login                     # hidden prompt; key goes to the OS keychain
barge init                      # writes ~/.config/barge/config.toml (mode 0600)
barge doctor
```

On headless Linux without an OS keychain, set `export AKASH_API_KEY=...` instead of `barge login`.

Upgrade explicitly with `barge update` (`barge update --check` checks PyPI without installing; `BARGE_NO_UPDATE_CHECK=1` disables session update notices).

No wallet, no mnemonic, no `provider-services`. The Akash Console API key spends the managed Console balance directly.

## Quickstart

```bash
# Scan live GPU bids (with VRAM ram_gi), then close. Costs nothing.
barge quote --gpu a100,h100 --hours 3 --max-usd-hr 1.0

# Print the SDL without deploying.
barge up exp1 --gpu a100:80Gi --persist 50Gi --max-usd-hr 1.0 --dry-run

# Rent, upload, run, inspect, download verified outputs, and verify teardown.
barge up exp1 --gpu a100:80Gi --preset pytorch --hours 3 --max-usd-hr 1.0 --budget 2.50 --persist 50Gi \
  --setup 'pip install -q pandas timm'
barge put exp1 data.tgz
barge put exp1 train.py
barge files exp1 --json
barge sh  exp1 'tar xzf data.tgz && nvidia-smi'
barge exec exp1 train --resume 'python train.py --epochs 40'
barge job exp1 train --json
barge logs exp1 train --tail 6000
barge logs exp1 train --follow      # stream live logs until the job ends
barge cost exp1
barge wait exp1 train --every 120 --get out/:./out --down
barge canary --json
```

One command, one box:

```bash
barge run --gpu a100 --max-usd-hr 0.6 --hours 1 --budget 0.6 \
  --put train.py --get out/:./out -- python train.py
```

CPU smoke first, for fractions of a cent:

```bash
barge up cpu1 --gpus 0 --image python:3.12-slim --cpu 1 --mem 1Gi --disk 2Gi \
  --persist 1Gi --hours 1 --max-usd-hr 0.05 --budget 0.05
```

## Presets, GPU Variants, and Serving

- Curated image presets: `--preset vllm` (`vllm/vllm-openai:v0.6.4.post1`), `--preset pytorch` (`pytorch/pytorch:2.5.1-cuda12.4-cudnn9-runtime`), `--preset pytorch-devel` (`pytorch/pytorch:2.5.1-cuda12.4-cudnn9-devel`, includes `gcc` and `nvcc` for Triton/`torch.compile`), `--preset whisper` (`python:3.12-slim` + `faster-whisper`).
- Pin GPU VRAM variants with `model:ram`, e.g. `--gpu a100:80Gi` or `--gpu a100:40Gi`.
- Port `8000` is reserved for the box agent. Serve models on `localhost:8081`:

```bash
barge up serve1 --preset vllm --gpu a100:80Gi --hours 2 --max-usd-hr 1.0 --budget 2.0
barge exec serve1 serve --resume "vllm serve org/model --port 8081"
barge sh serve1 'curl -sf http://localhost:8081/health && echo up'
barge exec serve1 eval 'python client.py --base http://localhost:8081'
barge kill serve1 serve
barge down serve1
barge canary --json
```

## JSON Contract & Exit Codes (0.2.0)

Passing `--json` on any verb emits exactly one JSON document on stdout (`outcome`, `exit_code`, `message`, `next`, plus verb data). Progress lines and logs go to stderr.

Starting in `0.2.0`, every outcome maps to a fixed, non-colliding exit code (`0..15`), plus `128 + sig` on OS signals (`130` SIGINT, `143` SIGTERM). Non-zero remote job exits always return CLI code `1` (`job_failed`) with the raw remote code in `job_exit`:

| Exit | Outcome | Meaning |
|---|---|---|
| `0` | `ok` | Command succeeded |
| `1` | `job_failed` | Remote job exited non-zero (raw code in `job_exit`) |
| `2` | `invalid_input` | Bad flags, arguments, config, or names |
| `3` | `job_lost` | Job lost to container restart or closed deployment |
| `4` | `box_unreachable` | Box stopped answering |
| `5` | `close_unconfirmed` | Akash did not confirm close; run `barge ls` and `barge gc --yes` |
| `6` | `budget_exceeded` | Hard `--budget` or daily `budget_usd_per_day` cap reached |
| `7` | `download_failed` | `get` or SHA-256 verification failed |
| `8` | `partial_inventory` | Partial results on unreachable box or Console outage |
| `9` | `corrupt_state` | Damaged `store.db` or `installation.id`; run `barge doctor --repair` |
| `10` | `no_offer` | No acceptable bids under cap or filters |
| `11` | `start_failed` | Boot, setup, or `/health` timed out |
| `12` | `cancelled` | Stopped by user or runtime deadline reached |
| `13` | `akash_rejected` | Console API key or request rejected |
| `14` | `not_found` | Box, job, or remote path does not exist |
| `15` | `unexpected_spend` | `barge canary` detected unexpected or still-billing deployments |

## Python SDK

```python
import barge

spec = barge.BoxSpec(
    gpu_models=("a100",),
    max_usd_hr=1.0,
    hours=3.0,
    budget_usd=2.50,
    persist="50Gi",
)

with barge.Box("exp1", spec) as box:
    box.put("data.tgz")
    job = box.run("train", "python train.py", resume=True)
    outcome = job.wait(gets=["out/:./out"])
    print(outcome.kind, outcome.data.get("job_exit"))

# One-shot helper:
outcome = barge.run(
    barge.BoxSpec(gpu_models=("a100",), max_usd_hr=1.0, hours=1.0, budget_usd=1.0),
    "python train.py",
    puts=["train.py"],
    gets=["out/:./out"],
)
print(outcome.kind, outcome.data.get("receipt", {}).get("cost_usd"))
```

Leaving the context manager closes and verifies the box. `barge.Box("exp1")` (with no `spec`) attaches without renting.

## MCP Server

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

Exposes 20 typed tools backed by the same workflows and `COMMAND_REGISTRY`: `quote`, `up`, `put`, `get`, `files`, `sh`, `run_job`, `job_status`, `jobs`, `kill`, `wait_job`, `status`, `cost`, `receipt`, `down`, `list_active`, `canary`, `gc`, `ledger`, and `doctor` (note: `list_active` maps to `ls`, `run_job` to `exec`, `job_status` to `job`, `wait_job` to `wait`).

## Architecture & Guarantees

```text
you / agent ── HTTPS 443 ──► provider ingress ──► box agent :8000 ──► /w
                                  ▲                    │
                                  │                    ├─ 1 MB chunked PUT + SHA-256 /commit
                                  │                    ├─ jobs + exit file
                                  │                    └─ .boots + boot_id
                            real certificate
```

- **Strict unidirectional architecture:** `kernel` -> `store` (SQLite WAL `store.db` + `installation.id`) -> `akash` (live `/blocks` clock, integer `runtimeLimitHours`) -> `remote` (stdlib-only `agent.py`, atomic `.barge-part.<upload_id>` staging) -> `workflows` (`read/` vs `write/`) -> `surfaces` (`cli`, `sdk`, `mcp`).
- **Guarantees G1 to G10:** No orphan billing, installation-scoped cleanup, hard spend caps, typed outcomes, SHA-256 verified atomic transfers, idempotent opens, cancel-in-any-phase, image-failure isolation, and full attempt ledgers. See [docs/GUARANTEES.md](docs/GUARANTEES.md) and [docs/statechart.mmd](docs/statechart.mmd).
- **Security:** Providers can read everything inside the container and SDL. Never upload secrets. Your Akash Console key stays in the OS keychain or `AKASH_API_KEY`.

## Verification

Run the canonical 14-gate suite (ruff, architectural linter, `mypy --strict`, 442 pytest tests, statechart & feature-map drift checks, 2,000-seed lifecycle simulator, 5,000-seed G11 chaos simulator, TLC formal checks, AST mutation gate, cold-agent evals, isolated wheel smoke, GPU replay dry run):

```bash
bash scripts/verify.sh
```

See https://runbarge.com/docs/ (or https://runbarge.com/docs.md) for full documentation and [CHANGELOG.md](CHANGELOG.md) for release notes.
