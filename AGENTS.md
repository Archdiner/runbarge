# Repo invariants

Short rules for contributors and agents. CI enforces the ones marked.

## Spend

- Only `up` and `run` rent. Every other verb attaches to an existing box.
- `up` and `run` require `--max-usd-hr`. Pass `--hours`; prefer `--budget`.
- Live tests are opt-in (`BARGE_LIVE=1`), capped, and followed by `barge ls`.
- Close only through an `OwnedDeployment` built from local state. Never close by
  dseq from the Console.

## State and money

- Write the intent before `POST /deployments`; close it after a verified close.
- Write the box record when the deployment exists, not after readiness, so
  `ls` never calls our own box untracked.
- Success only on an observed exit 0. Every other ending is a typed outcome.

## Code

- `core/` and `sim/` are pure: no network, clock, filesystem or subprocess.
- `box/agent.py` is stdlib only; `box/client.py` may use requests.
- Comments are short and lowercase, or there are none.
- Before commit: `ruff check`, `ruff format --check`, `lint-imports`,
  `mypy --strict` on the five boundary files, and the unittest suite.
- No em dashes in docs or output. No AI attribution.

## Docs and release

- Port 8000 belongs to the box agent. Serving recipes use 8081.
- The version lives in `pyproject.toml` and `src/barge/__init__.py`; a test
  asserts they match.
- A release tag must match the version. `publish.yml` runs the tests first.
- The site is `site/`. `scripts/deploy_site.sh` copies `docs/setup.md` and
  `SKILL.md` before deploying.
