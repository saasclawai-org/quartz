#!/bin/bash
# deploy-seed.sh — single source of truth deploy for the Quartz seed node.
# Closes the Dec-18 "deployment split-brain": the seed used to run stale
# hand-edited copies of testnet.py / quartz/*.py while the workspace advanced.
# Rule now: /srv/quartz-node must ALWAYS be byte-identical to
# ~/.openclaw/workspace/quartz/reference-node (code only — never data).
#
# Usage:
#   deploy-seed.sh check     # drift check only (exit 1 = drift)
#   deploy-seed.sh deploy    # backup -> copy code -> restart -> verify
#   deploy-seed.sh diff      # show the actual diffs
set -euo pipefail
SRC="/home/nmoore/.openclaw/workspace/quartz/reference-node"
DST="/srv/quartz-node"
FILES=(testnet.py $(cd "$SRC" && ls quartz/*.py))

check() {
  local drift=0
  for f in "${FILES[@]}"; do
    if ! cmp -s "$SRC/$f" "$DST/$f"; then echo "DRIFT: $f"; drift=1; fi
  done
  if [ "$drift" = 0 ]; then echo "CLEAN — seed matches workspace byte-for-byte (${#FILES[@]} files)"; fi
  return $drift
}

case "${1:-check}" in
  check) check ;;
  diff)
    for f in "${FILES[@]}"; do cmp -s "$SRC/$f" "$DST/$f" || diff -u "$DST/$f" "$SRC/$f"; done ;;
  deploy)
    # 1. backup current seed code
    TS=$(date -u +%Y%m%d-%H%M%S)
    sudo mkdir -p "/srv/quartz-node-backups/$TS"
    for f in "${FILES[@]}"; do sudo cp "$DST/$f" "/srv/quartz-node-backups/$TS/$(basename "$f")"; done
    echo "backup -> /srv/quartz-node-backups/$TS"
    # 2. NEVER touch data: only copy code files listed above
    for f in "${FILES[@]}"; do sudo cp "$SRC/$f" "$DST/$f"; done
    echo "copied ${#FILES[@]} files"
    # 3. restart + verify
    sudo systemctl restart quartz-testnet
    sleep 5
    systemctl is-active quartz-testnet
    H=$(curl -s -m 10 http://127.0.0.1:21100/api/v1/info | python3 -c "import json,sys; print(json.load(sys.stdin)['height'])")
    echo "seed serving, height $H"
    check || true
    ;;
  *) echo "usage: deploy-seed.sh check|diff|deploy"; exit 2 ;;
esac
