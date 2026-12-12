#!/usr/bin/env python3
"""Quartz pay-to-pin service (testnet).

Watches the chain for QZ payments to the pin-service wallet; for each
payment, pins the oldest outstanding mode-3 pin request (an on-chain
message `m3 sha256:<64hex> ipfs:<CIDv0>`), verifies the content digest
against the chain hash, and posts an `m3r` receipt message on-chain.

Also serves the browser demo API (127.0.0.1:21110, nginx-proxied at
/pin-demo/): file->IPFS add, demo payment (signed rail), live status.

State persists to pin-service-state.json so restarts never double-pin.
"""
import hashlib
import http.server
import json
import os
import re
import subprocess
import sys
import threading as _threading
import time
import urllib.error
import urllib.request

NODE = os.environ.get('PIN_NODE_URL', 'http://127.0.0.1:21100')
PIN_WALLET = os.environ.get('PIN_WALLET',
                            'QmyidSvoJtg9v4tqqD9oE6FU7JNmBPidmV')
STATE_FILE = os.environ.get('PIN_STATE', os.path.join(
    os.path.dirname(os.path.abspath(__file__)), 'pin-service-state.json'))
POLL_S = float(os.environ.get('PIN_POLL_S', '10'))
IPFS = os.environ.get('PIN_IPFS', '/usr/local/bin/ipfs')
REQ_RE = re.compile(
    r'^m3 sha256:([0-9a-f]{64}) ipfs:(Qm[1-9A-HJ-NP-Za-km-z]{44})$')

# --- demo API config ---
DEMO_PORT = int(os.environ.get('PIN_DEMO_PORT', '21110'))
ADD_MAX_BYTES = int(os.environ.get('PIN_ADD_MAX', '65536'))
FAUCET_WALLET = os.environ.get('PIN_FAUCET_WALLET',
                               '/srv/quartz-node/faucet-wallet.json')
FEE_QZ = 10.0


def http_json(path, payload=None):
    req = urllib.request.Request(NODE + path, headers={
        'User-Agent': 'QuartzPinService/1.0'})
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        req.add_header('Content-Type', 'application/json')
        req.get_method = lambda: 'POST'
    with urllib.request.urlopen(req, data=data, timeout=30) as r:
        return json.loads(r.read().decode())


def load_state():
    try:
        with open(STATE_FILE) as f:
            st = json.load(f)
    except Exception:
        st = {}
    st.setdefault('payments_seen', [])
    st.setdefault('requests_seen', [])
    st.setdefault('pinned', {})
    st.setdefault('queue', [])
    st.setdefault('retry_payments', [])
    return st


def save_state(st):
    tmp = STATE_FILE + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(st, f, indent=1)
    os.replace(tmp, STATE_FILE)


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def try_pin(req, timeout=180):
    """Fetch content, verify sha256 against the chain digest, pin.

    Returns None on success or an error string.
    """
    cid, digest = req['cid'], req['digest']
    try:
        p = subprocess.run([IPFS, 'cat', cid], capture_output=True,
                           timeout=timeout)
        if p.returncode != 0:
            return f"ipfs cat failed: {p.stderr.decode()[:90]}"
        actual = hashlib.sha256(p.stdout).hexdigest()
        if actual != digest:
            return f"digest mismatch: {actual[:16]} != {digest[:16]}"
        p = subprocess.run([IPFS, 'pin', 'add', cid], capture_output=True,
                           timeout=120)
        if p.returncode != 0:
            return f"pin add failed: {p.stderr.decode()[:90]}"
        return None
    except subprocess.TimeoutExpired:
        return "ipfs timeout"
    except Exception as e:
        return str(e)[:90]


def post_receipt(req, pay):
    text = (f"m3r pin ok {req['cid']} fee {pay['qz']}QZ "
            f"pay_tx {pay['txid'][:16]}")
    try:
        r = http_json('/api/v1/messages/send', {
            'from': 'pin-service', 'to': req.get('from', ''), 'text': text})
        log(f"receipt queued: {r.get('txid', '?')} -> {text}")
        return r.get('txid', '') or None
    except Exception as e:
        log(f"receipt post failed: {e}")
        return None


def main():
    st = load_state()
    start_demo_api()
    log(f"pay-to-pin service up: wallet {PIN_WALLET[:12]}... node {NODE}")
    while True:
        try:
            # 1. Pin requests from on-chain messages (pending + confirmed)
            msgs = http_json('/api/v1/messages').get('messages', [])
            for m in msgs:
                txid = m.get('txid', '')
                if not txid or txid in st['requests_seen']:
                    continue
                st['requests_seen'].append(txid)
                match = REQ_RE.match((m.get('data_text') or '').strip())
                if match:
                    digest, cid = match.group(1), match.group(2)
                    if (cid not in st['pinned']
                            and all(q['cid'] != cid for q in st['queue'])):
                        st['queue'].append({
                            'cid': cid, 'digest': digest,
                            'from': m.get('from', ''), 'msg_txid': txid})
                        log(f"pin request queued: {cid[:16]}... "
                            f"from {m.get('from', '')[:16]}")
            st['requests_seen'] = st['requests_seen'][-500:]

            # 1b. Retry pins that failed under an already-paid fee — the
            # payment stays OPEN until the pin succeeds (3 attempts,
            # then parked with the fee retained and logged).
            for rp in list(st['retry_payments']):
                if time.time() < rp.get('next_try', 0):
                    continue
                rp['attempts'] = rp.get('attempts', 0) + 1
                err = try_pin(rp['req'], timeout=60)
                if err:
                    if rp['attempts'] >= 3:
                        log(f"pin abandoned after {rp['attempts']} attempts: "
                            f"{rp['req']['cid'][:16]}... — fee retained "
                            f"(pay_tx {rp['pay']['txid'][:16]})")
                        st['retry_payments'].remove(rp)
                    else:
                        rp['next_try'] = time.time() + 45
                        log(f"retry pin FAILED ({err}) — attempt "
                            f"{rp['attempts']}/3, next in 45s")
                    continue
                st['pinned'][rp['req']['cid']] = {
                    'digest': rp['req']['digest'],
                    'pay_tx': rp['pay']['txid'][:16],
                    'ts': int(time.time()), 'from': rp['req'].get('from', '')}
                _rc = post_receipt(rp['req'], rp['pay'])
                if _rc:
                    st['pinned'][rp['req']['cid']]['receipt'] = _rc
                st['retry_payments'].remove(rp)
                log(f"PINNED (retry) {rp['req']['cid']}")

            # 2. Payments received by the pin wallet (0-conf included)
            addr = http_json(f'/api/v1/address/{PIN_WALLET}/txs?min_amount=1')
            pays = (addr.get('transactions') or addr.get('txs') or [])
            for p in pays:
                txid = p.get('txid', '')
                if not txid or txid in st['payments_seen']:
                    continue
                st['payments_seen'].append(txid)
                qz = p.get('amount_qz', p.get('amount_sats', 0) / 1e8)
                pay = {'txid': txid, 'qz': qz}
                log(f"payment seen: {qz} QZ (tx {txid[:16]})")
                if not st['queue']:
                    log("no outstanding pin request — fee retained")
                    continue
                req = st['queue'].pop(0)
                err = try_pin(req)
                if err:
                    log(f"pin FAILED ({err}) — fee stays open, retrying")
                    st['retry_payments'].append({
                        'pay': pay, 'req': req, 'attempts': 0,
                        'next_try': time.time() + 45})
                else:
                    st['pinned'][req['cid']] = {
                        'digest': req['digest'], 'pay_tx': txid[:16],
                        'ts': int(time.time()), 'from': req.get('from', '')}
                    _rc = post_receipt(req, pay)
                    if _rc:
                        st['pinned'][req['cid']]['receipt'] = _rc
                    log(f"PINNED {req['cid']}")
            st['payments_seen'] = st['payments_seen'][-500:]
            save_state(st)
        except Exception as e:
            log(f"cycle error: {e}")
        time.sleep(POLL_S)


# ---------------------------------------------------------------------------
# Browser demo API (nginx-proxied at /pin-demo/ — quartzchain.net/demos/pin.html)
# ---------------------------------------------------------------------------

_add_rate = {}      # ip -> [ts, ...] (10/hour)
_pay_rate = {}      # ip -> [ts, ...] (3/hour)
_pay_last = [0.0]   # 60s global cooldown between demo payments
_rate_lock = _threading.Lock()


def _rate_ok(bucket, ip, maxn, window):
    now = time.time()
    with _rate_lock:
        ts = [t for t in bucket.get(ip, []) if now - t < window]
        if len(ts) >= maxn:
            bucket[ip] = ts
            return False
        ts.append(now)
        bucket[ip] = ts
        return True


def _demo_add(raw):
    """Add uploaded bytes to IPFS WITHOUT pinning — the pin is what the fee buys."""
    if not raw:
        return 400, {'error': 'empty body'}
    if len(raw) > ADD_MAX_BYTES:
        return 413, {'error': f'too large ({len(raw)} bytes, max {ADD_MAX_BYTES})'}
    tmp = f"/tmp/pin-demo-{os.getpid()}-{int(time.time() * 1000)}"
    with open(tmp, 'wb') as f:
        f.write(raw)
    try:
        p = subprocess.run([IPFS, 'add', '-q', tmp], capture_output=True,
                           timeout=120)
        if p.returncode != 0:
            return 500, {'error': f'ipfs add failed: {p.stderr.decode()[:120]}'}
        cid = p.stdout.decode().strip().splitlines()[-1].strip()
        return 200, {'cid': cid, 'sha256': hashlib.sha256(raw).hexdigest(),
                     'size': len(raw)}
    except subprocess.TimeoutExpired:
        return 504, {'error': 'ipfs add timeout'}
    except Exception as e:
        return 500, {'error': str(e)[:120]}
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _demo_pay():
    """Signed-rail demo payment: 10 QZ from the demo faucet wallet to the pin wallet."""
    now = time.time()
    with _rate_lock:
        if now - _pay_last[0] < 60:
            return 429, {'error': 'demo faucet cooldown — retry in ~60s'}
        _pay_last[0] = now
    try:
        with open(FAUCET_WALLET) as f:
            w = json.load(f)
    except Exception as e:
        return 500, {'error': f'faucet wallet unreadable: {e}'}
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    try:
        from quartz.crypto import sign_message
    except Exception as e:
        return 500, {'error': f'quartz package unavailable: {e}'}
    amount_sats = int(FEE_QZ * 1e8)
    msg = f"{w['address']}{PIN_WALLET}{amount_sats}".encode()
    sig = sign_message(bytes.fromhex(w['private_key']), msg)
    payload = json.dumps({
        'from': w['address'], 'to': PIN_WALLET, 'amount': FEE_QZ,
        'signature': sig.hex(), 'public_key': w['public_key'],
    }).encode()
    req = urllib.request.Request(
        NODE + '/api/v1/send', data=payload, headers={
            'Content-Type': 'application/json',
            'User-Agent': 'QuartzPinService/1.0'})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            d = json.loads(r.read().decode())
        return 200, {'txid': d.get('txid', ''), 'amount_qz': FEE_QZ,
                     'status': d.get('status', 'sent')}
    except urllib.error.HTTPError as e:
        try:
            reason = json.loads(e.read().decode() or '{}').get('error', '')
        except Exception:
            reason = f'HTTP {e.code}'
        return e.code, {'error': reason or f'HTTP {e.code}'}
    except Exception as e:
        return 500, {'error': str(e)[:120]}


def _demo_pins():
    st = load_state()
    pinned = [dict(cid=c, **v) for c, v in st.get('pinned', {}).items()]
    pinned.sort(key=lambda x: x.get('ts', 0), reverse=True)
    return {
        'wallet': PIN_WALLET, 'fee_qz': FEE_QZ,
        'queue': len(st.get('queue', [])),
        'pins_total': len(pinned),
        'pinned': pinned[:12],
    }


class _DemoHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # quiet — journald only needs the service log
        pass

    def _client_ip(self):
        return self.headers.get('X-Real-IP') or self.client_address[0]

    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith('/pins'):
            _cid = None
            if '?' in self.path:
                for _kv in self.path.split('?', 1)[1].split('&'):
                    if _kv.startswith('cid='):
                        _cid = _kv[4:]
            st = load_state()
            if _cid:
                # Per-CID lookup — the demo page's receipt watcher uses
                # this (works beyond the /messages 50-block window).
                entry = st['pinned'].get(_cid)
                self._send(200, {'wallet': PIN_WALLET, 'fee_qz': FEE_QZ,
                                 'pinned': bool(entry),
                                 'entry': entry or None})
            else:
                self._send(200, _demo_pins())
        elif self.path.startswith('/health'):
            self._send(200, {'ok': True, 'wallet': PIN_WALLET,
                             'fee_qz': FEE_QZ})
        else:
            self._send(404, {'error': 'not found'})

    def do_POST(self):
        ip = self._client_ip()
        if self.path.startswith('/add'):
            if not _rate_ok(_add_rate, ip, 10, 3600):
                self._send(429, {'error': 'rate limit: 10 adds/hour'})
                return
            try:
                n = int(self.headers.get('Content-Length', '0') or 0)
            except ValueError:
                n = 0
            raw = self.rfile.read(min(n, ADD_MAX_BYTES + 1)) if n else b''
            code, obj = _demo_add(raw)
            self._send(code, obj)
        elif self.path.startswith('/pay'):
            if not _rate_ok(_pay_rate, ip, 3, 3600):
                self._send(429, {'error': 'rate limit: 3 demo payments/hour'})
                return
            code, obj = _demo_pay()
            self._send(code, obj)
        else:
            self._send(404, {'error': 'not found'})


def start_demo_api():
    srv = http.server.ThreadingHTTPServer(('127.0.0.1', DEMO_PORT),
                                          _DemoHandler)
    t = _threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    log(f"demo API up: 127.0.0.1:{DEMO_PORT} (add/pay/pins/health)")


if __name__ == '__main__':
    main()
