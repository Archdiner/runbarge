# barge: maintainer guide

`barge` rents Akash GPUs from an agent session through the Akash Console API,
runs jobs in a container agent, and closes the deployment. PyPI distribution:
`runbarge`. CLI: `barge`.

Live: https://runbarge.com · PyPI: https://pypi.org/project/runbarge/ ·
Repo: https://github.com/Archdiner/runbarge (private).

## Repo map

| Path | What it is |
|---|---|
| `src/barge/kernel/` | pure domain: state reducer, accounting, budget, decisions, diagnose, images, inventory, sdl, spec, tags, ids, outcome |
| `src/barge/store/` | SQLite WAL persistence (`store.db`), `WriteStore`/`ReadStore`, integrity-checked `installation.id`, liveness locks, legacy 0.1 migration |
| `src/barge/akash/` | Console API client, typed `IdempotentOp`/`MutatingOp`, live `/blocks` clock, OCI registry preflight, single `requests` transport |
| `src/barge/remote/` | stdlib-only container agent (`agent.py`, port 8000), typed HTTPS `BoxClient`, atomic transfer staging |
| `src/barge/workflows/read/` | read-only workflows (`ls`, `files`, `jobs`, `job`, `status`, `cost`, `ledger`, `receipt`, `canary`, `doctor`) using `ReadEnv` only |
| `src/barge/workflows/write/` | mutating workflows (`up`, `down`, `run`, `quote`, `exec`, `put`, `get`, `sh`, `kill`, `wait`, `gc`, `login`, `demo`, `update`, `uninstall`, `skill`) |
| `src/barge/surfaces/cli/` | argparse parser, `io.py` (sole stdout/stderr/exit/signal boundary), human renderers |
| `src/barge/surfaces/sdk/` | public Python API (`barge.Box`, `barge.Job`, `barge.BoxSpec`, `barge.run`) |
| `src/barge/surfaces/mcp/` | MCP stdio server (`barge mcp`) wrapping the same `COMMAND_REGISTRY` and workflows |
| `tests/` | kernel, store, lifecycle, agent, boot, surfaces (CLI/SDK/MCP), invariants, SDL goldens, live contract |
| `spec/` | TLA+ model and the deliberately broken variant |
| `site/` | landing page, `llms.txt`, `_redirects`; docs copied at deploy |
| `scripts/` | architectural linter (`lint.py`), lifecycle simulator (`simulate.py`), OpenAPI check, site deploy |
| `docs/` | `setup.md` (agents), `AUDIT.md`, `INVARIANTS.md`, `GUARANTEES.md`, `SPEC.md`, `INCIDENTS.md` (field log) |

`SKILL.md` is the user-facing agent skill. `AGENTS.md` (this file) is for
maintainers.

## Spend rules

- Only `up` and `run` rent. Every other verb attaches to an existing box.
- Both require `--max-usd-hr`; always pass `--hours`; prefer `--budget`.
- Live tests are opt-in (`BARGE_LIVE=1`) and tiny: CPU, `--max-usd-hr 0.05`.
- Close only through `OwnedDeployment` built from local state. Never close a
  Console deployment by dseq.
- Run `barge ls` after every live test. `ours == 0` is the pass condition.

## State on a machine

```
~/.local/share/barge/
├── store.db             SQLite WAL database (runs, attempts, jobs, ledger, meta)
├── installation.id      integrity-checked installation id mirror
└── locks/RUN_ID.lock    flock held for the life of a starting process
```

Key lives in the OS keychain under service `barge`, user `akash`, or in
`AKASH_API_KEY`. Never print it. `barge uninstall --purge` removes the
keychain entry and the state directory.

## Invariants

Runtime guarantees G1 to G7 are in `docs/GUARANTEES.md`; the automation and
lifecycle contracts are in `docs/INVARIANTS.md` and `docs/AUDIT.md`; read them
before changing lifecycle code. The short version:

- intent before `POST /deployments`, verified close after `DELETE`
- box record exists as soon as the deployment exists, so `ls` never calls our
  own box untracked
- cleanup is installation-scoped and leaves foreign tags alone
- success only on an observed exit 0
- files are `.barge-part` or `.part` until checksummed and renamed
- a repeated `up` returns the same box
- `down` closes a box in any phase; a cancelled start rents nothing else
- the boot line is `sh`, finds `python3` or `python` on PATH or in a known
  venv dir, never contains `$(`
  (Kubernetes expands it), and stays alive with a message when python is
  missing, so a bad image is never a restart loop
- a container that runs without an answering agent is an image failure: no
  retry elsewhere, no mark against the provider
- every ended lease is a ledger row with provider, image, cause and cost
- a local record is freed only when Akash confirms the deployment closed

Development invariants live in `tests/test_invariants.py` and `ci.yml`:
version match, real project URLs, no job on port 8000, SDL always has a GPU
vendor and model, `jobs` name optional, no em dashes in user-facing text,
wheel contains the box agent, release tag matches the version.

## Field incidents

When a real session goes wrong (an agent stalls, spends without result,
works around barge, or reads its source to understand an error), add an entry
to `docs/INCIDENTS.md` before fixing it: the symptom as quoted, cost, root
cause, fix commit, test, and live replay. An entry closes only when a test
fails without the fix.

## Local checks

```bash
pip install -e ".[dev]"
ruff check src tests scripts
ruff format --check src tests scripts
python scripts/lint.py
mypy --strict src/barge
pytest tests -v
python scripts/simulate.py --seeds 2000
```

TLC (needs Java): run from `spec/` with `-config Barge.cfg Barge.tla`; the
broken variant must fail. CI does both.

Mutation testing is not a gate. `mutmut run` on `core/decisions.py` once killed
51 of 67; a later local run reported `segfault` for every mutant, so treat the
score as historical.

## Release

1. Bump `version` in `pyproject.toml` and `__version__` in
   `src/barge/__init__.py` (a test checks they match).
2. Run the local checks.
3. Commit, push, wait for CI.
4. Tag `vX.Y.Z` and publish a GitHub release, or dispatch `publish.yml`.
   The workflow runs the suite, checks the tag, builds, and uploads with OIDC
   when a pending trusted publisher exists. Until then, `uv publish` with a
   PyPI token works.

`barge update` is explicit, never automatic. It uses pip inside the venv,
`pipx upgrade` for pipx, or `uv tool upgrade` for uv tools, with caches
disabled so a new release is visible immediately. `barge update --check` and
`barge doctor` compare against PyPI, cached for six hours in
`update-check.json` under the state dir; `BARGE_NO_UPDATE_CHECK=1` disables it.
The first command in a shell session prints one notice to stderr when a newer
release exists, tracked per session in `update-seen.json` (`os.getsid(0)`, or
`BARGE_SESSION_ID`). `update`, `doctor` and `mcp` never show the notice.

## Site

`site/index.html` is hand-written. `docs/setup.md` and `SKILL.md` are copied
into `site/` by `scripts/deploy_site.sh`, so do not edit `site/setup.md` or
`site/SKILL.md` directly. Deploy needs a Cloudflare token with Pages:Edit,
DNS:Edit and Zone:Read:

```bash
CLOUDFLARE_API_TOKEN=... CLOUDFLARE_ACCOUNT_ID=... scripts/deploy_site.sh
```

The project is a Pages project, not a Worker. wrangler 4 needs `--force` only
when creating the project; the script handles that and deploys from `site/`.

## Live canary

The nightly job runs only with the schedule or manual dispatch. It uses a
separate Akash account so a bug cannot touch the main account.

1. Create a second Akash Console account, add $5, turn auto-reload off.
2. Create an API key on that account.
3. Store it as the repo secret `AKASH_CANARY_API_KEY`:

   ```bash
   gh secret set AKASH_CANARY_API_KEY
   ```

4. `gh workflow run ci.yml`, then confirm the nightly job ran the canary and
   ended with `ours == 0`.

Worst case per run is the CPU cap in `test_live_contract.py`: $0.05/h for one
hour. One run costs a fraction of a cent.

## Gotchas

- Port 8000 belongs to the box agent. Serve a model on 8081.
- `pipx` and `uv tool` environments can lack pip; `barge update` handles it.
- Providers may restart a container at any time; use `--persist` and `--resume`.
- The SDL and env token are visible to the provider. No secrets in an SDL.
- Ingress bodies cap around 1 MB; the client chunks.
- No em dashes in docs or output. No AI attribution in commits or docs.
