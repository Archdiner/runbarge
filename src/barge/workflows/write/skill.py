from __future__ import annotations

SKILL_SECTION = "## Barge"

SKILL = """---
name: barge
description: Rent Akash GPUs and run jobs with the barge CLI.
---

# barge

`barge up` and `barge run` rent a box and require `--max-usd-hr`. `exec`,
`put`, `get`, `sh`, `logs`, `job`, `jobs`, `kill`, `wait`, `cost`, `status`
and `down` attach to an existing box and never spend.

```bash
barge up NAME --gpu a100,h100 --hours 3 --max-usd-hr 1.0 --persist 50Gi
barge put NAME data.tgz
barge exec NAME train --resume "python train.py"
barge wait NAME train --get out/:./out --down
barge ls
```

Always pass `--hours` and `--max-usd-hr`. Use `--persist` for anything over a
few minutes. `exec --resume` reruns the same command after a restart, so the
job must be safe to rerun. Use `wait --get --down` so the box closes as soon
as outputs are safe. Run `ls` before saying nothing is running. Never close a
deployment barge did not create.

`barge down NAME` works while a box is still starting. `barge cost` with no
name shows today's spend, including starts that never got ready. When there is
no acceptable offer, the error lists the reason and the flags to try next. If
the container runs but barge's agent never answers, the image is the problem
(it needs `sh` and `python3` or `python`), so do not retry other providers.

Serving: `barge exec NAME serve --resume "vllm serve ... --port 8081"`, then
`barge job NAME serve`, `barge sh NAME 'curl -sf localhost:8081/health'`, run
clients with `exec`, `barge kill NAME serve`, then `down`. A server never
exits, so do not `wait` on it.
"""
