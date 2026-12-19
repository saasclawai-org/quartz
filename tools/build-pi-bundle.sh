#!/usr/bin/env bash
# Build the Raspberry Pi node bundle from the current repo + live chain snapshot.
# Usage: bash tools/build-pi-bundle.sh [output-dir]
# Publish: cp result to /srv/saasclaw/projects/quartz/repo/downloads/
#          (keep the dated name AND overwrite unversioned quartz-pi-node.tar.gz)
set -euo pipefail
cd "$(dirname "$0")/.."

OUT="${1:-/tmp}"
STAMP="$(date +%Y%m%d)"
STAGE_PARENT="$(mktemp -d)"
STAGE="$STAGE_PARENT/quartz-pi-node"
mkdir -p "$STAGE"

cp -r reference-node/quartz "$STAGE/"
cp reference-node/testnet.py "$STAGE/"
chmod +x reference-node/pi-bundle/install.sh
cp reference-node/pi-bundle/install.sh \
   reference-node/pi-bundle/quartz-node.service \
   reference-node/pi-bundle/quartz-llm.service \
   reference-node/pi-bundle/p1-mode.txt \
   reference-node/pi-bundle/README.md "$STAGE/"
# LLM node flavor (spike 001) — install.sh enables it via INSTALL_LLM=…
cp spikes/001-llm-node/llm_node.py "$STAGE/"

# Network graph beacon — install.sh crons it every 2 min
# (canonical source: site/downloads/beacon.py, also served at
# quartzchain.net/downloads/beacon.py)
cp site/downloads/beacon.py "$STAGE/"

# Chain snapshot: bake the live node's current chain so fresh installs start at
# the tip. (Reinstalls never clobber existing on-Pi chain data — install.sh.)
mkdir -p "$STAGE/testnet-data"
if [ -f /srv/quartz-node/testnet-data/chain.json ]; then
  cp /srv/quartz-node/testnet-data/chain.json "$STAGE/testnet-data/"
else
  echo "WARNING: no live chain.json found — bundle will have an empty snapshot"
fi
# Registered mining device keys — the PoW matrix needs these to validate
# keyed miners' blocks during sync (keyed unlock, 2026-12-18).
cp /srv/quartz-node/miner_keys.json "$STAGE/"
cp /srv/quartz-node/allowed_miners.json "$STAGE/"

find "$STAGE" -name __pycache__ -type d -exec rm -rf {} + 2>/dev/null || true

tar czf "$OUT/quartz-pi-node-$STAMP.tar.gz" -C "$STAGE_PARENT" quartz-pi-node
echo "Built $OUT/quartz-pi-node-$STAMP.tar.gz ($(stat -c%s "$OUT/quartz-pi-node-$STAMP.tar.gz") bytes)"
