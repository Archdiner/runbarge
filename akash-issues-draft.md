# Akash issues from a Console-API user

From one account (managed wallet, Console API key), September to December
2026. Facts only. The dseqs are in the ledger if anyone wants the raw events.

## 1. Container kill reasons and events are not visible to tenants

A GPU lease is killed by kubelet on a roughly 30 minute cadence, then every 4
to 5 minutes, on three unrelated providers. The container comes back empty. The
only signal a tenant sees is a boot counter in `/w`.

```
DSEQ          provider        GPU    lifetimes
1789507711909 siamaidol SG    H100   39 min
1789509427175 overclock hou2  A100   36, 4.7, 4.5, 4 min
1789513023492 overclock WDC   H100   30 min
                              later: 18 boots in 45 min, min 4.4 min
```

Events show only `Killing`, `BackOff`, `StatefulSet SuccessfulDelete/Create`.
No `OOMKilled`, `Evicted`, `Unhealthy` or `Preempted`; observed generation did
not change. From inside: 36 GB of 64 GiB, `oom_kill 0`, 30 of 50 GiB ephemeral,
node disk 14 percent, escrow funded. An idle `sleep` loop was killed too.

Ask: expose `lastState.terminated` (reason and exit code) and the pod's events
to Console-API users, or a lease restart history endpoint. The provider gateway
is reachable from a normal machine, but a sandboxed agent cannot use it, and
`akt provider lease-status` needs a keyring account.

## 2. Logs, events, readiness and files over REST on 443

Deployments, bids and leases work over `console-api.akash.network`. Everything
operational is on the provider: `/lease/{dseq}/{gseq}/{oseq}/status`, `/logs`,
`/kubeevents`, `/shell`. The JWT endpoint is on the Console API and is
reachable. The provider endpoints it is meant for are Tier 2, use a self-signed
certificate pinned to the provider wallet, and are unreachable from a 443-only
sandbox.

Consequences seen in practice:

- Readiness is indistinguishable from death: the ingress returns 503 or 404
  while the image pulls, and 404 when a provider is gone. Clients add a start
  deadline and guess.
- Files have no API. Every project builds its own upload server inside the
  container and exposes it through the ingress. Before that server starts, the
  ingress returns 502.
- A restart wipes `/out`, with no event or log line that says so. The only
  signal was a status file getting shorter.

Ask: first-class REST over 443 for Console-key users: status, logs (offset and
tail), events, and a signed file or tar download. Shell exec is already in
progress upstream (akash-network/console#3079, PR #3097); files and events
should follow the same shape.

## 3. Console-key support in the official MCP server

`github.com/akash-network/mcp` authenticates with `AKASH_MNEMONIC`. A
credit-card or managed-wallet account has no mnemonic to paste, so the MCP
server cannot spend the balance the Console shows. It installs, registers, and
then fails or does nothing.

Ask: accept a Console API key (the same `x-api-key` the REST API uses), or
document loudly that the MCP is wallet-only.

## 4. Docs gaps that cost real leases

- **CPU architecture.** A local arm64 build gives `no match for platform in
  manifest` and `ErrImagePull`. The `--platform linux/amd64` fix is not in the
  deploy guide. Hit twice.
- **SDL schema drift.** `storage` as an object vs array, `cmd` vs `args`,
  `service:` nesting, `uakt` vs `uact`. Each is a validation error discovered
  one at a time.
- **Cheapest bid is not cheapest.** An "any GPU" request leased an 8 GB card
  for a 22 GB model. A bid price ceiling and a GPU model filter belong in every
  client.
- **Price spread.** The same job drew $0.18/h and $3.20/h bids in one market
  probe. Without a ceiling, a launcher can take a 10x bid.
- **Containers are disposable.** One line, "assume `/w` is the only thing that
  survives", would save an hour per project.
- **Ingress limits.** Request bodies are about 1 MB and requests are dropped
  around 60 s. Uploads must be chunked; long work must be a background job.
  Responses are not capped, but downloads and log tails are still chunked
  because of the 60 s drop.
- **Provider trust.** The SDL and the container env are visible to the
  provider. Say so next to the token example.

## 5. What would have prevented most of the wasted spend

1. A visible restart and kill reason.
2. A file and log API over 443.
3. A readiness state that distinguishes "pulling" from "dead".
4. A documented price ceiling and GPU model filter pattern.
5. Console-key auth in the MCP.
