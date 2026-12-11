#!/usr/bin/env python3
"""Quartz node beacon — anonymous self-registration for the public network
graph at https://quartzchain.net/network.html

Posts {node_id, role, height} to the seed every run. Cron it every 2 min
(root if /opt/quartz-node is root-owned):

    */2 * * * * python3 /opt/quartz-node/beacon.py >/dev/null 2>&1

node_id: a random 32-hex tag generated once per node (no identity)."""
import json, os, sys, urllib.request

SEED = os.environ.get('QUARTZ_BEACON_URL', 'https://quartzchain.net/api/v1/nodes/register')
NODE_DIR = os.environ.get('QUARTZ_NODE_DIR', '/opt/quartz-node')
ROLE = os.environ.get('QUARTZ_ROLE', 'gateway')

id_path = os.path.join(NODE_DIR, 'node-id')
try:
    node_id = open(id_path).read().strip()
except OSError:
    node_id = os.urandom(16).hex()
    try:
        with open(id_path, 'w') as f:
            f.write(node_id)
    except OSError:
        pass  # read-only node dir — ephemeral id for this run

try:
    info = json.load(urllib.request.urlopen('http://localhost:21100/api/v1/info', timeout=10))
    height = int(info.get('height', 0))
except Exception:
    height = 0

body = json.dumps({'node_id': node_id, 'role': ROLE, 'height': height}).encode()
req = urllib.request.Request(SEED, data=body, headers={'Content-Type': 'application/json'})
try:
    print(urllib.request.urlopen(req, timeout=10).read().decode())
except Exception as e:
    print('beacon failed:', e)
    sys.exit(1)
