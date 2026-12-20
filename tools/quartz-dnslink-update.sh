#!/bin/bash
# quartz-dnslink-update.sh <root-cid>
# Updates the DNSLink TXT record for ipfs.quartzchain.net to point at <root-cid>.
# Reads the scoped Cloudflare token from /root/.secrets/cloudflare-quartz.ini (root-only).
# Deployed copy: /usr/local/bin/quartz-dnslink-update.sh (root, 700).
# Zone: quartzchain.net (id hardcoded below — zone-scoped token, single zone).
set -euo pipefail
CID="${1:?usage: quartz-dnslink-update.sh <root-cid>}"
TOKEN=$(sed -n 's/^dns_cloudflare_api_token[[:space:]]*=[[:space:]]*//p' /root/.secrets/cloudflare-quartz.ini | head -1)
ZID="2a99e460168926a55093d31702a14730"
NAME="_dnslink.ipfs.quartzchain.net"
CONTENT="dnslink=/ipfs/${CID}"

api() { curl -s --max-time 20 -H "Authorization: Bearer ${TOKEN}" -H "Content-Type: application/json" "$@"; }

RID=$(api "https://api.cloudflare.com/client/v4/zones/${ZID}/dns_records?type=TXT&name=${NAME}" \
      | python3 -c "import json,sys; r=json.load(sys.stdin).get('result') or []; print(r[0]['id'] if r else '')")

if [ -n "${RID}" ]; then
  api -X PUT -d "{\"type\":\"TXT\",\"name\":\"${NAME}\",\"content\":\"${CONTENT}\",\"ttl\":60}" \
      "https://api.cloudflare.com/client/v4/zones/${ZID}/dns_records/${RID}" \
      | python3 -c "import json,sys; d=json.load(sys.stdin); print('dnslink TXT updated ->', d['result']['content'] if d.get('success') else d.get('errors'))"
else
  api -X POST -d "{\"type\":\"TXT\",\"name\":\"${NAME}\",\"content\":\"${CONTENT}\",\"ttl\":60}" \
      "https://api.cloudflare.com/client/v4/zones/${ZID}/dns_records" \
      | python3 -c "import json,sys; d=json.load(sys.stdin); print('dnslink TXT created ->', d['result']['content'] if d.get('success') else d.get('errors'))"
fi
