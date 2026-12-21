#!/usr/bin/env python3
"""Quartz node beacon — anonymous self-registration for the public network
graph at https://quartzchain.net/network.html

Registers {node_id, role, height, miners} via GET query params (2026-12-11:
Cloudflare blocks POSTs from some egress IPs — the GET path rides the same
transport as the node's sync traffic). Cron it every 2 min (root if
/opt/quartz-node is root-owned):

    */2 * * * * python3 /opt/quartz-node/beacon.py >/dev/null 2>&1

node_id: a random 32-hex tag generated once per node (no identity).
miners:  the node's active miner fleet (truncated addresses + hashrate),
         so the graph can draw which miners are served by which node."""
import json, os, sys, urllib.request
from urllib.parse import urlencode

SEED = os.environ.get('QUARTZ_BEACON_URL', 'https://quartzchain.net/api/v1/nodes/register')
NODE_DIR = os.environ.get('QUARTZ_NODE_DIR', '/opt/quartz-node')
ROLE = os.environ.get('QUARTZ_ROLE', 'gateway')
NODE_PORT = os.environ.get('QUARTZ_NODE_PORT', '21100')
LOCAL = 'http://localhost:%s' % NODE_PORT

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
    info = json.load(urllib.request.urlopen(LOCAL + '/api/v1/info', timeout=10))
    height = int(info.get('height', 0))
except Exception:
    height = 0

# Active miners served by THIS node (boards submitting through it) —
# truncated addresses + hashrate, comma-separated for the query string.
try:
    act = json.load(urllib.request.urlopen(LOCAL + '/api/v1/miners/active', timeout=10))
    ml = act.get('miners', []) if isinstance(act, dict) else []
    miners = ','.join((m.get('address', '')[:10] + ':' + str(m.get('hashrate', 0)))
                      for m in ml if m.get('address')
                      and m.get('source', 'transport') == 'transport')
except Exception:
    miners = ''

# 2026-12-13: observed ESP-NOW mesh relay edges — (relayer, finder) pairs
# this node saw while accepting mesh-relayed finds. Capped to keep the GET
# query modest; the graph draws them as dashed miner↔miner links.
try:
    me = json.load(urllib.request.urlopen(LOCAL + '/api/v1/mesh/edges', timeout=10))
    el = me.get('edges', []) if isinstance(me, dict) else []
    edges = ','.join((e.get('relayer', '')[:10] + ':' + e.get('finder', '')[:10])
                     for e in el[:40]
                     if e.get('relayer') and e.get('finder'))
except Exception:
    edges = ''

qs = urlencode({'node_id': node_id, 'role': ROLE, 'height': height,
                'miners': miners, 'edges': edges})
# 2026-12-12: Cloudflare 403s the default Python-urllib UA on quartzchain.net
# (diagnosed live: the same URL 200s with curl/QuartzNode UA and 403s with
# Python-urllib). The node's own sync HTTP already rides QuartzNode/1.0 and
# passes all day — send the same UA.
req = urllib.request.Request(SEED + '?' + qs,
                             headers={'User-Agent':
                                      'QuartzNode/1.0 (+https://quartzchain.net)'})
try:
    print(urllib.request.urlopen(req, timeout=10).read().decode())
except Exception as e:
    print('beacon failed:', e)
    sys.exit(1)
