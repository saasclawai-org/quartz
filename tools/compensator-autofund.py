#!/usr/bin/env python3
"""compensator-autofund.py — keeps the relay-compensator wallet funded.

The rule (Norman, 2026-12-18): the faucet wallet drips TOPUP_QZ to the
relay-compensator wallet whenever its balance drops below THRESHOLD_QZ.
Hourly cron. Guards: the faucet never drains below MIN_FAUCET_QZ; max one
drip per run. At the P2 fork the on-chain relayer share activates and this
retires with the compensator demo.
"""
import json
import sys
import urllib.request

sys.path.insert(0, '/srv/quartz-node')
from quartz.crypto import sign_message  # noqa: E402

NODE = 'http://127.0.0.1:21100'
FAUCET_WALLET_FILE = '/srv/quartz-node/faucet-wallet.json'
COMPENSATOR_ADDR = 'R7Fdhjq1UkDsKY3khuJabZ2MwqDZjaX1NP'
THRESHOLD_QZ = 20.0
TOPUP_QZ = 50.0
MIN_FAUCET_QZ = 100.0


def get_json(url, data=None, timeout=20):
    req = urllib.request.Request(url, data=data,
                                 headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def balance(addr):
    return float(get_json(f'{NODE}/api/v1/address/{addr}').get('balance_qz', 0))


def send(fw, to_addr, amount_qz):
    from_addr, pub_hex = fw['address'], fw['public_key']
    priv = bytes.fromhex(fw['private_key'])
    sats = int(round(amount_qz * 1e8))
    msg = f"{from_addr}{to_addr}{sats}".encode()
    sig = sign_message(priv, msg)
    body = json.dumps({'from': from_addr, 'to': to_addr, 'amount': amount_qz,
                       'signature': sig.hex(), 'public_key': pub_hex}).encode()
    return get_json(f'{NODE}/api/v1/send', data=body)


def main():
    comp = balance(COMPENSATOR_ADDR)
    if comp >= THRESHOLD_QZ:
        print(f'[autofund] compensator {comp:.5f} QZ >= {THRESHOLD_QZ} — no drip')
        return
    fw = json.load(open(FAUCET_WALLET_FILE))
    faucet = balance(fw['address'])
    if faucet < MIN_FAUCET_QZ + TOPUP_QZ:
        print(f'[autofund] SKIP: faucet {faucet:.5f} QZ too low '
              f'(keep >= {MIN_FAUCET_QZ + TOPUP_QZ})')
        return
    resp = send(fw, COMPENSATOR_ADDR, TOPUP_QZ)
    new_comp = balance(COMPENSATOR_ADDR)
    print(f"[autofund] dripped {TOPUP_QZ} QZ faucet -> compensator | "
          f"compensator now {new_comp:.5f} | faucet now {faucet - TOPUP_QZ:.5f} | "
          f"resp: {json.dumps(resp)[:160]}")


if __name__ == '__main__':
    main()
