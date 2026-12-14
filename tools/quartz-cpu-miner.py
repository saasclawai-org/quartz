#!/usr/bin/env python3
"""Quartz CPU miner — difficulty-controller perturbation rig (2026-12-12).

Mines real firmware-exact CrystalHash PoW against the seed's P1 template
path over the same work/submit contract the ESP32 boards use:

    GET  /api/v1/mining/work?address=<addr>&hashrate=<h>
      -> {job_id, height, header(80B hex), target_bits}
    POST /api/v1/mining/submit {job_id, header, nonce, address}

PoW input: the served 80-byte header VERBATIM + the mining nonce appended
as 8 little-endian bytes — crystal_hash_firmware(header, nonce,
scratchpad_size=16K, software_hmac_fallback=True), the classic-board
variant the validator reproduces among its (size, fallback) candidates.
The miner keeps hashing one template until the TIP changes (prev_hash
differs on a poll), exactly like a board mining its buffer.

--target-hps paces the miner so N miners add exactly the hashrate the
experiment wants (spike/drop testing for the work-rate controller that
went live 2026-12-12, commit 27fc809).
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, '/srv/quartz-node')
from quartz.crystal_hash import crystal_hash_firmware, check_difficulty

SEED = 'http://127.0.0.1:21100'
HERE = os.path.dirname(os.path.abspath(__file__))
WALLET_FILE = os.path.join(HERE, 'quartz-cpu-miner-wallet.json')


def get_wallet(path=None):
    with open(path or WALLET_FILE) as f:
        return json.load(f)


def poll_work(addr, hps):
    url = (f"{SEED}/api/v1/mining/work?address={urllib.parse.quote(addr)}"
           f"&hashrate={int(hps)}")
    with urllib.request.urlopen(url, timeout=5) as r:
        return json.load(r)


def submit(job_id, header_hex, nonce, addr, hps, gates_hex=None):
    payload = {'job_id': job_id, 'header': header_hex, 'nonce': nonce,
               'address': addr, 'hashrate': int(hps)}
    if gates_hex:
        payload['gates'] = gates_hex
    body = json.dumps(payload).encode()
    req = urllib.request.Request(f"{SEED}/api/v1/mining/submit", data=body,
                                 headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            return {'status': 'http_%d' % e.code, 'detail': e.read().decode()[:160]}
        except Exception:
            return {'status': 'http_%d' % e.code}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--target-hps', type=float, default=400.0,
                    help='paced hashrate this miner contributes')
    ap.add_argument('--scratch', type=int, default=16384,
                    help='CrystalHash scratchpad size (16K = classic LITE)')
    ap.add_argument('--id', default='cpu')
    ap.add_argument('--nonce-base', type=int, default=0,
                    help="start of this miner's nonce range — partition the "
                         "space across miners sharing a template, else two "
                         "miners at nonce 0 duplicate the same searches")
    ap.add_argument('--wallet', default=None,
                    help='wallet JSON path — coinbase payouts land on its '
                         'address (default: quartz-cpu-miner-wallet.json '
                         'next to this script)')
    ap.add_argument('--mining-key-file', default=None,
                    help='JSON file with {"key": "<32-byte hex>"} — enables '
                         'the keyed gate variant (registered with the seed)')
    a = ap.parse_args()

    addr = get_wallet(a.wallet)['address']
    mkey = None
    if a.mining_key_file:
        with open(a.mining_key_file) as f:
            mkey = bytes.fromhex(json.load(f)['key'])
        print(f"[{a.id}] mining key loaded — keyed gates active", flush=True)
    print(f"[{a.id}] wallet {addr} | target {a.target_hps:.0f} H/s | "
          f"scratch {a.scratch}", flush=True)

    hashes = 0
    t0 = time.time()
    found = 0
    last_stat = time.time()
    tpl = None      # {prev_hash, header, hex, bits, job_id, height}
    nonce = 0
    next_poll = 0.0

    while True:
        now = time.time()
        # pacing: keep cumulative hashes <= target * elapsed
        allowed = a.target_hps * (now - t0)
        if hashes > allowed:
            time.sleep(min((hashes - allowed) / a.target_hps, 1.0))
            continue

        if now >= next_poll:
            try:
                job = poll_work(addr, a.target_hps)
                hb = bytes.fromhex(job['header'])
                ph = hb[4:36]
                if tpl is None or ph != tpl['prev_hash']:
                    tpl = {'prev_hash': ph, 'header': hb, 'hex': job['header'],
                           'bits': int(job['target_bits']),
                           'job_id': job['job_id'],
                           'height': job.get('height')}
                    nonce = a.nonce_base
                    print(f"[{a.id}] template tip h={tpl['height']} "
                          f"bits={tpl['bits']} ph={ph.hex()[:12]}", flush=True)
                next_poll = now + 1.0
            except Exception as e:
                print(f"[{a.id}] poll error: {e}", flush=True)
                next_poll = time.time() + 2.0
                continue

        if tpl is None:
            time.sleep(0.2)
            continue

        # mining burst
        won = None
        for _ in range(25):
            gates = []
            h = crystal_hash_firmware(tpl['header'], nonce,
                                      scratchpad_size=a.scratch,
                                      software_hmac_fallback=True,
                                      device_key=mkey,
                                      gate_states_out=gates)
            hashes += 1
            if check_difficulty(h, tpl['bits']):
                won = (nonce, h, ''.join(gates))
                break
            nonce += 1

        if won:
            n, h, gh = won
            print(f"[{a.id}] ⛏ FOUND nonce={n} hash={h.hex()[:20]} "
                  f"bits={tpl['bits']} — submitting", flush=True)
            resp = submit(tpl['job_id'], tpl['hex'], n, addr, a.target_hps, gh)
            found += 1
            print(f"[{a.id}] submit #{found}: {json.dumps(resp)[:200]}", flush=True)
            nonce = n + 1
            next_poll = 0.0   # force re-poll — tip likely advanced

        if now - last_stat > 30:
            last_stat = now
            el = now - t0
            print(f"[{a.id}] stats: {hashes} hashes, {hashes/el:.1f} H/s avg, "
                  f"{found} found", flush=True)


if __name__ == '__main__':
    main()
