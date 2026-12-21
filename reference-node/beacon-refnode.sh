#!/usr/bin/env bash
# Beacon for the :21101 reference node (registers with the seed on localhost).
# Cron: */2 * * * * (same cadence the pi-bundle installer uses on the Pi).
export QUARTZ_NODE_PORT=21101
export QUARTZ_NODE_DIR=/home/nmoore/.openclaw/workspace/quartz/reference-node/testnet-data
export QUARTZ_BEACON_URL=http://127.0.0.1:21100/api/v1/nodes/register
exec python3 /home/nmoore/.openclaw/workspace/quartz/reference-node/pi-bundle/beacon.py
