# Security Policy

## Trust Boundary (Important)

- **Akash providers can read everything inside your container and SDL.** Do not
  upload secrets, private keys, or sensitive data to rented boxes without
  explicit agreement.
- **Your Akash Console API key (`AKASH_API_KEY`)** stays in your local OS
  keychain (`barge login`) or environment variable. Barge never prints it and
  never embeds it in container SDLs.
- **Box agent token:** Each box generates a random per-box token solely to gate
  the container agent on port 8000. Because the Akash SDL currently has no
  encrypted secret environment field (AEP-92), treat the provider as able to
  inspect container env vars.
- **Installation-scoped cleanup:** Barge only closes deployments recorded in
  local state or tagged with the local installation ID (`BARGE_RUN_ID`).

## Reporting a Vulnerability

Please report security vulnerabilities privately through GitHub Security
Advisories on `Archdiner/runbarge` rather than opening a public issue:

https://github.com/Archdiner/runbarge/security/advisories/new

Include reproduction steps, `barge --version`, and OS/Python details. Never
include real `AKASH_API_KEY` values in reports.
