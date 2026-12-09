# barge: maintainer guide

`barge` (PyPI `runbarge`) rents Akash GPUs through the Akash Console API,
runs jobs in a stdlib container agent on port 8000, and verifies deployment
close. User-facing agent instructions live in `SKILL.md`.

## Source of truth

- CLI, MCP, and exit-code contract: `FEATURE_MAP.json` (generated from `src/barge/surfaces/registry.py`)
- Lifecycle state machine: `docs/statechart.mmd` (derived from `src/barge/kernel/state.py`)
- Runtime guarantees and invariants: `docs/GUARANTEES.md`, `docs/INVARIANTS.md`, `docs/INCIDENTS.md`
- Formal TLA+ models: `spec/Barge.tla`, `spec/BargeG11.tla` (plus deliberately broken variants)
- Canonical verification gate: `scripts/verify.sh`

## Package layout (unidirectional, enforced by `scripts/lint.py`)

```text
src/barge/
  kernel/     pure domain, zero I/O or wall clocks
  store/      SQLite WAL database + integrity-checked installation.id
  akash/      Akash Console REST client + live block clock
  remote/     stdlib-only box agent (agent.py) + HTTPS client + atomic staging
  workflows/  read/ and write/ orchestration
  surfaces/   cli/, sdk/, and mcp/ wrappers around COMMAND_REGISTRY
```

## Rules

- Only `up` and `run` rent (`--max-usd-hr` required; prefer `--hours` and `--budget`).
- Close only through local state (`store.db`), never raw Console dseqs.
- Live tests are opt-in (`BARGE_LIVE=1`), tiny CPU only, and must end with `barge canary --json` showing `ours == 0`.
- Act II features (durable failover, `$BARGE_CKPT` sync, `watch`, webhooks) are hard-gated behind `BARGE_EXPERIMENTAL=1` or `--experimental`.
- Port 8000 belongs to the box agent; serve user models on 8081.
- Never print `AKASH_API_KEY` or place secrets in SDLs.
- Zero `# noqa`, `# type: ignore`, `# TODO`, `# HACK`, zero em dashes in docs/output, zero AI attribution in commits or docs.

## Verification and release

Run the full offline verification suite (ruff, architectural lint, mypy strict,
statechart/feature-map drift, pytest, simulators, TLC, mutation gate, cold-agent
evals, wheel smoke, CLI cold start, GPU replay dry run):

```bash
scripts/verify.sh
```

Release: bump `version` in `pyproject.toml` and `__version__` in
`src/barge/__init__.py`, update `CHANGELOG.md`, run `scripts/verify.sh`, tag
`vX.Y.Z`, and publish via GitHub release (`publish.yml`). The runbarge.com
website and docs publisher live in a separate repository (`Archdiner/runbarge-site`).
