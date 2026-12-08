#!/usr/bin/env bash
# Deploy site/ to Cloudflare Pages and point runbarge.com at it.
# Needs CLOUDFLARE_API_TOKEN with Pages:Edit, DNS:Edit and Zone:Read,
# plus CLOUDFLARE_ACCOUNT_ID.
set -euo pipefail

cd "$(dirname "$0")/.."
: "${CLOUDFLARE_API_TOKEN:?set CLOUDFLARE_API_TOKEN}"
: "${CLOUDFLARE_ACCOUNT_ID:?set CLOUDFLARE_ACCOUNT_ID}"

cp docs/setup.md site/setup.md
cp SKILL.md site/SKILL.md

npx --yes wrangler@latest pages project create runbarge \
  --production-branch main >/dev/null 2>&1 || true
npx --yes wrangler@latest pages deploy site \
  --project-name runbarge --branch main

api="https://api.cloudflare.com/client/v4/accounts/${CLOUDFLARE_ACCOUNT_ID}"
auth=(-H "Authorization: Bearer ${CLOUDFLARE_API_TOKEN}" -H "Content-Type: application/json")

for host in runbarge.com www.runbarge.com; do
  curl -sf "${auth[@]}" -X POST \
    "${api}/pages/projects/runbarge/domains" \
    -d "{\"name\":\"${host}\"}" >/dev/null 2>&1 || true
done

zones=$(curl -sf "${auth[@]}" \
  "https://api.cloudflare.com/client/v4/zones?name=runbarge.com")
zone=$(printf '%s' "$zones" | python3 -c \
  'import json,sys; print(json.load(sys.stdin)["result"][0]["id"])')

for host in runbarge.com www.runbarge.com; do
  curl -sf "${auth[@]}" -X POST \
    "https://api.cloudflare.com/client/v4/zones/${zone}/dns_records" \
    -d "{\"type\":\"CNAME\",\"name\":\"${host}\",\"content\":\"runbarge.pages.dev\",\"proxied\":true}" \
    >/dev/null 2>&1 || true
done

echo "deployed. check https://runbarge.com/setup.md"
