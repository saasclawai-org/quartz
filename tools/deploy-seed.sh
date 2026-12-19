#!/usr/bin/env bash
# deploy-seed.sh — deploy workspace node code to the seed (/srv/quartz-node).
# Encodes the 2026-12-18 deploy sequence (AGENTS.md § Deployment mechanics):
#   dry-run staging + verify_pinned import test → backups → sudo cp + chown →
#   restart quartz-testnet → post-checks (active, no errors, height resumes).
#
# Usage:
#   deploy-seed.sh                 DRY-RUN: stage + import-test, touches nothing
#   deploy-seed.sh --execute       real deploy (backups + copy + chown + restart)
#   deploy-seed.sh --list          show workspace-vs-deployed diffs
#
# The workspace (reference-node/) is canonical. The deployed seed copy may have
# root-owned files — the copies run under sudo and get chowned back to nmoore.
# Rollback after a bad deploy: sudo cp <file>.bak-<stamp> <file> && restart.
set -euo pipefail

SEED_DIR="/srv/quartz-node"
WS_DIR="$(cd "$(dirname "$0")/../reference-node" && pwd)"
DRYRUN_DIR="/tmp/seed-dryrun"
STAMP="$(date +%Y%m%d-%H%M%S)"
FILES=(
  testnet.py
  quartz/consensus.py
  quartz/params.py
  quartz/blockchain.py
  quartz/crypto.py
  quartz/crystal_hash.py
  quartz/quantum_crypto.py
  quartz/sqlite_store.py
  quartz/node.py
)

MODE="${1:-dryrun}"
EXECUTE=0
case "$MODE" in
  --execute) EXECUTE=1 ;;
  --list)
    for f in "${FILES[@]}"; do
      diff -q "$WS_DIR/$f" "$SEED_DIR/$f" >/dev/null 2>&1 || echo "DIFFERS: $f"
    done
    echo "(identical files not shown)"
    exit 0 ;;
esac

echo "== files to deploy =="
CHANGED=()
for f in "${FILES[@]}"; do
  if ! diff -q "$WS_DIR/$f" "$SEED_DIR/$f" >/dev/null 2>&1; then
    CHANGED+=("$f")
    echo "  DIFFERS: $f"
  fi
done
if [ ${#CHANGED[@]} -eq 0 ]; then
  echo "Nothing to deploy — workspace matches the deployed seed."
  exit 0
fi

if [ "$EXECUTE" -eq 0 ]; then
  echo "== DRY-RUN: staging to $DRYRUN_DIR (the live seed is untouched) =="
  rm -rf "$DRYRUN_DIR"
  sudo cp -r "$SEED_DIR" "$DRYRUN_DIR"
  sudo chown -R nmoore:nmoore "$DRYRUN_DIR"
  for f in "${CHANGED[@]}"; do
    cp "$WS_DIR/$f" "$DRYRUN_DIR/$f"
  done
  echo "== import test (verify_pinned + module boot) =="
  ENVV=$(systemctl show quartz-testnet -p Environment --value)
  cd "$DRYRUN_DIR"
  # shellcheck disable=SC2086
  env $ENVV python3 -c "import testnet; print('IMPORT OK — verify_pinned passed')" 2>&1 | tail -3
  echo "== dry-run complete. Re-run with --execute to deploy for real. =="
  exit 0
fi

echo "== EXECUTE: real deploy =="
for f in "${CHANGED[@]}"; do
  sudo cp "$SEED_DIR/$f" "$SEED_DIR/$f.bak-$STAMP"
  sudo cp "$WS_DIR/$f" "$SEED_DIR/$f"
  sudo chown nmoore:nmoore "$SEED_DIR/$f"
  echo "  deployed: $f (backup: $f.bak-$STAMP)"
done

echo "== restart quartz-testnet =="
sudo systemctl restart quartz-testnet
sleep 10
systemctl is-active quartz-testnet

echo "== post-checks =="
REJECTS=$(sudo journalctl -u quartz-testnet --since "-1 min" --no-pager | grep -ciE "ERROR|Traceback" || true)
echo "error/traceback lines since restart: $REJECTS"
curl -s http://127.0.0.1:21100/api/v1/info | python3 -c "import json,sys; d=json.load(sys.stdin); print('seed height:', d.get('height'), '| difficulty:', d.get('difficulty'))"
echo "== done. Rollback: sudo cp $SEED_DIR/<file>.bak-$STAMP <file> && sudo systemctl restart quartz-testnet =="
