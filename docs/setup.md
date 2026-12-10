# Set up Barge

Paste this into your coding agent:

> set up https://runbarge.com/setup.md

If that URL does not resolve yet, use `docs/setup.md` from the checkout.

## For the agent

1. Install the CLI (macOS, Linux, or WSL; native Windows is not supported).

   ```bash
   pipx install runbarge
   ```

   If pipx is missing, use uv:

   ```bash
   uv tool install runbarge
   ```

   From a checkout, for development:

   ```bash
   pip install -e .
   ```

   That editable install lives in the active Python environment. If the
   human switches conda environments, `barge` disappears until they switch
   back. Use pipx or uv tool for normal use.

2. Check the machine.

   ```bash
   barge --version
   barge doctor
   ```

   If the version is older than https://pypi.org/project/runbarge/, run
   `barge update` first. `barge update --check` reports without installing.
   Updates are explicit, never automatic. A one-line notice on the first
   command in a session means the same thing.

   If it says the key is missing, stop and give the human the four steps in
   "The human-only Akash step" below. Then wait for them to run `! barge login`.

3. Write default spend guardrails and install the agent instructions.

   ```bash
   barge init
   barge skill install
   ```

   `barge init` writes `~/.config/barge/config.toml` (mode 0600) with a
   default daily budget cap (`budget_usd_per_day = 10.0`).

   For OpenCode, point skill install at the config directory:

   ```bash
   barge skill install --path ~/.config/opencode
   ```

4. Run the two-minute end-to-end demo.

   ```bash
   barge demo
   ```

   It uses a free trial GPU when one is available, otherwise a CPU box (a
   fraction of a cent). It prints a receipt and closes the box.

5. Tell the human what they can ask for:

   - "train this model on an A100 for under $2"
   - "sweep these three learning rates on one GPU"
   - "run this eval and bring back the JSON"
   - "what is the cheapest A100 right now?"

## The human-only Akash step

The agent cannot do these:

1. Create an Akash account at https://runbarge.com/akash (our Console referral
   link).
2. Add a card in the Console. Credits are prepaid; Barge never holds or prices
   compute.
3. Create an API key in Console, Settings, API Keys.
4. Run `! barge login` in the agent session. The prompt is hidden, the key goes
   to the OS keychain, and it never enters the chat.

`AKASH_API_KEY` still works for CI. Barge never prints the key.

## Every doctor result and what to do

| Doctor says | What to do |
|---|---|
| `key missing` | Human runs the four steps above, then `! barge login` |
| `key not ok` | The key was rejected. Create a new one in Console and run `! barge login` |
| `balance is low` | Add a card or top up at https://console.akash.network |
| `network not ok` | Allow HTTPS to `console-api.akash.network` on 443 |
| `N tracked box(es) still open` | Run `barge ls`, then `barge down NAME` |
| `no acceptable bid` | Lower `--mem` or `--disk`, drop `--persist`, or raise `--max-usd-hr` |
| `close failed` | Run `barge ls`, then `barge gc --yes`; do not assume the box closed |
| `corrupt state` (exit 9) | Run `barge doctor --repair --json` to rebuild `store.db` from `installation.id` |

## The rules Barge gives the agent

- Rent with `up` or `run`. Always pass `--max-usd-hr` and `--hours` (prefer `--budget`).
- Attach with `exec`, `put`, `get`, `files`, `sh`, `logs`, `job`, `jobs`, `kill`,
  `wait`, `cost`, `status`, `receipt`, `down`, `canary`. These never spend.
- Use `wait --get ... --down` so outputs are SHA-256 verified and the box closes.
- `exec --resume` can run a job twice. Make jobs idempotent.
- Run `barge canary --json` (and `barge ls`) before saying nothing is running (`ours == 0`).
- Never close a deployment Barge did not create. The account can hold other
  people's boxes.
- Full reference: https://runbarge.com/docs/ (Markdown: https://runbarge.com/docs.md).
