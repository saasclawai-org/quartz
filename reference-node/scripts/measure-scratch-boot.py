#!/usr/bin/env python3
"""Scratch boot + RSS measurement for the sqlite storage port.

Boots a scratch node (QUARTZ_NO_MINER=1), measures boot time (spawn →
/info 200), RSS at boot, then RSS after the heavy full-chain endpoints
(/blocks/since/0 = full 7k-block materialization, /address scan), dumps
every /api/v1 response shape to files for the wire-diff, then SIGTERMs.
"""

import json
import os
import signal
import subprocess
import sys
import time
import urllib.request

def get(url, timeout=120):
    req = urllib.request.Request(url, headers={'Accept-Encoding': 'gzip',
                                               'User-Agent': 'QuartzNode/1.0'})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        if r.headers.get('Content-Encoding', '').lower() == 'gzip':
            import gzip
            raw = gzip.decompress(raw)
        return raw

def rss_kb(pid):
    with open(f'/proc/{pid}/status') as f:
        for line in f:
            if line.startswith('VmRSS:'):
                return int(line.split()[1])
    return -1

def measure(node_dir, port, env_extra, out_prefix, label):
    env = dict(os.environ)
    env.update(env_extra)
    env['QUARTZ_NO_MINER'] = '1'
    t0 = time.time()
    proc = subprocess.Popen([sys.executable, 'testnet.py'], cwd=node_dir,
                            env=env, stdout=subprocess.DEVNULL,
                            stderr=subprocess.STDOUT)
    boot_s = None
    info = None
    deadline = time.time() + 180
    while time.time() < deadline:
        try:
            raw = get(f'http://127.0.0.1:{port}/api/v1/info', timeout=5)
            boot_s = time.time() - t0
            info = json.loads(raw)
            with open(out_prefix + '.info.json', 'wb') as f:
                f.write(raw)
            break
        except Exception:
            time.sleep(0.2)
    if boot_s is None:
        proc.kill()
        raise RuntimeError(f'{label}: node never came up')
    time.sleep(2.0)  # settle (writer thread idle, caches warm)
    rss_boot = rss_kb(proc.pid)

    # Heavy endpoints — full-chain materialization in both lanes
    heavy = [
        ('/api/v1/blocks/since/0', '.blocks-since-0.json'),
        ('/api/v1/blocks/since/7000', '.blocks-since-7000.json'),
        ('/api/v1/address/R226s94zpHFzZwaRr3dnv9usBooC4YDsFd', '.address.json'),
        ('/api/v1/miner/R226s94zpHFzZwaRr3dnv9usBooC4YDsFd/stats', '.miner-stats.json'),
        ('/api/v1/block/5', '.block-5.json'),
        ('/api/v1/block/0', '.block-0.json'),
        ('/api/v1/mesh/edges', '.mesh-edges.json'),
        ('/api/v1/miners/active', '.miners-active.json'),
        ('/api/v1/miners', '.miners.json'),
        ('/api/v1/nodes', '.nodes.json'),
        ('/api/v1/nodes/adjustments', '.adjustments.json'),
        ('/api/v1/messages', '.messages.json'),
        ('/api/v1/blocks/recent', '.blocks-recent.json'),
        ('/api/v1/mining/verify-stats', '.verify-stats.json'),
        ('/api/v1/dev-fund', '.dev-fund.json'),
        ('/api/v1/snapshot', '.snapshot.json'),
    ]
    for path, suffix in heavy:
        raw = get(f'http://127.0.0.1:{port}{path}')
        with open(out_prefix + suffix, 'wb') as f:
            f.write(raw)
    time.sleep(2.0)  # GC settle after full scans
    rss_after = rss_kb(proc.pid)

    # a second snapshot pull (sqlite export path warm)
    t1 = time.time()
    get(f'http://127.0.0.1:{port}/api/v1/snapshot')
    snap2_s = time.time() - t1

    proc.send_signal(signal.SIGTERM)
    try:
        proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
    return {
        'label': label,
        'boot_s': round(boot_s, 2),
        'rss_boot_mb': round(rss_boot / 1024, 1),
        'rss_after_full_scan_mb': round(rss_after / 1024, 1),
        'snapshot_s': round(snap2_s, 2),
        'height': info.get('height'),
        'supply_qz': info.get('total_supply_qz'),
        'best_hash': info.get('best_hash'),
    }

if __name__ == '__main__':
    runs = []
    base = '/tmp/qz-scratch'
    runs.append(measure(f'{base}/json', 21198, {'QUARTZ_STORAGE': 'json'},
                        f'{base}/out-json', 'json'))
    runs.append(measure(f'{base}/sqlite', 21199, {'QUARTZ_STORAGE': 'sqlite'},
                        f'{base}/out-sqlite', 'sqlite (pre-migrated)'))
    runs.append(measure(f'{base}/automigrate', 21197, {'QUARTZ_STORAGE': 'sqlite'},
                        f'{base}/out-automigrate', 'sqlite (auto-migrate at boot)'))
    print(json.dumps(runs, indent=2))
    with open(f'{base}/measurements.json', 'w') as f:
        json.dump(runs, f, indent=2)
