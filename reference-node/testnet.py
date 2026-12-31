#!/usr/bin/env python3
"""
Quartz Testnet Node — runs a full node with genesis block, mining simulation,
and a JSON-RPC API for the block explorer.

This is the SEED node for the Quartz testnet. It:
1. Mines the genesis block (or loads it if already mined)
2. Simulates ESP32 miners finding blocks (for demo purposes)
3. Serves a JSON API for block explorers and wallets
4. Persists the chain to disk
"""

import hashlib
import ipaddress
import json
import math
import os
import signal
import struct
import tempfile
import time
import threading
import collections

# 2026-08-31: serialize /send — ThreadingHTTPServer lets concurrent payments
# race on UTXO selection and mint conflicting transactions.
_SEND_LOCK = threading.Lock()

# P1 verification cutover (2026-12-11): mining pipeline mode, read from
# p1-mode.txt at startup —
#   legacy    — server-built zero-merkle work tokens + SHA-256 blocks (pre-P1)
#   templates — serve REAL merkle-bound block templates; server still builds
#               blocks on submit (transition phase)
#   adopt     — server mining OFF: board-found blocks are adopted directly
#               (CrystalHash PoW via crystal_hash_firmware reconstruction)
# Flip = write p1-mode.txt + restart.
try:
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'p1-mode.txt')) as _f:
        P1_MODE = _f.read().strip() or 'legacy'
except Exception:
    P1_MODE = 'legacy'
try:
    from quartz import consensus as _qc
    _qc.P1_POW_MODE = P1_MODE
except Exception:
    pass


class FaucetRateLimiter:
    """Testnet faucet limits: 1 drip per address per 24h, 5 per source IP per
    hour. allow() is check-only; commit() records AFTER a successful drip so
    transient failures never burn quota. In-memory (resets on restart — fine
    for a testnet faucet)."""
    ADDR_WINDOW_S = 86400
    IP_WINDOW_S = 3600
    IP_MAX = 5

    def __init__(self):
        self._by_addr = {}   # address -> last drip ts
        self._by_ip = {}     # ip -> [drip ts, ...]
        self._lock = threading.Lock()

    def allow(self, address, ip):
        now = time.time()
        with self._lock:
            last = self._by_addr.get(address)
            if last is not None and now - last < self.ADDR_WINDOW_S:
                return False, int(self.ADDR_WINDOW_S - (now - last)), '1 per address / 24h'
            recent = [t for t in self._by_ip.get(ip, []) if now - t < self.IP_WINDOW_S]
            if len(recent) >= self.IP_MAX:
                return False, int(self.IP_WINDOW_S - min(recent)) + 1, f'{self.IP_MAX} per IP / hour'
        return True, 0, ''

    def commit(self, address, ip):
        now = time.time()
        with self._lock:
            self._by_addr[address] = now
            self._by_ip.setdefault(ip, []).append(now)


FAUCET_LIMIT = FaucetRateLimiter()


class IPRateLimiter:
    """Generic per-IP sliding-window limiter for public POST endpoints."""

    def __init__(self, max_events, window_s):
        self.max = max_events
        self.window = window_s
        self._events = {}    # ip -> [ts, ...]
        self._lock = threading.Lock()

    def allow(self, ip):
        """Returns (allowed, retry_after_s)."""
        now = time.time()
        with self._lock:
            ts = [t for t in self._events.get(ip, []) if now - t < self.window]
            if len(ts) >= self.max:
                self._events[ip] = ts
                return False, int(self.window - (now - ts[0])) + 1
            ts.append(now)
            self._events[ip] = ts
            return True, 0


MSG_RATE_MIN = IPRateLimiter(10, 60)     # messages/send: 10/min per IP
MSG_RATE_HOUR = IPRateLimiter(60, 3600)  # ...and 60/hour per IP
PENDING_MSGS_MAX = 500                   # carrier queue cap (drains ~10/block)


def _client_ip(handler):
    """The address a per-IP rate limit should count a request against.

    ASSUMPTION (seed deployment): the web server accepts traffic on 80 and
    443 only from Cloudflare, which sets CF-Connecting-IP to the visitor's
    address and overwrites any value a client sends, then proxies to the
    node on loopback. So a loopback peer means "arrived through the web
    server", and only then are its headers believed:
      - CF-Connecting-IP — the visitor (set by Cloudflare);
      - else X-Real-IP — what the web server saw ($remote_addr). That is a
        Cloudflare edge address, shared by many visitors, when the request
        did not arrive through Cloudflare — still better than one bucket.
    A client that connects directly (a LAN board, a local process) is not
    behind the web server and writes its own headers, so they are ignored
    and its own address is used. X-Forwarded-For is never used: Cloudflare
    APPENDS the visitor to that list, so its first value is client-chosen.
    """
    peer = handler.client_address[0]
    if not (peer == '::1' or peer == '::ffff:127.0.0.1' or peer.startswith('127.')):
        return peer
    for name in ('CF-Connecting-IP', 'X-Real-IP'):
        value = (handler.headers.get(name) or '').strip()
        try:
            return str(ipaddress.ip_address(value))
        except ValueError:
            continue          # absent or not an IP address: try the next source
    return peer

def _record_relay_edge(chain, finder, relayer):
    """Record one ACCEPTED relayed find (finder ← relayer) for the mesh graph.

    2026-12-27: called only after a relayed block has passed accept_block.
    The mesh-relay compensator pays 0.84 QZ per relayer per block height
    from these edges, so a relayed find that fails the check must never
    be recorded (it used to be, before the check, and was paid for).
    Never raises: the graph is best-effort, as before."""
    try:
        if not (finder and relayer):
            return
        edges = getattr(chain, 'relay_edges', None)
        if edges is None:
            edges = chain.relay_edges = {}
        now = time.time()
        if len(edges) > _MESH_EDGE_MAX:
            for key in [kk for kk, e in edges.items()
                        if now - e['last_ts'] > _MESH_EDGE_TTL_S]:
                edges.pop(key, None)
        fk = finder.encode()[:6].hex()
        rk = relayer.encode()[:6].hex()
        e = edges.get((fk, rk))
        if e is None and len(edges) < _MESH_EDGE_MAX:
            e = edges[(fk, rk)] = {
                'finder': finder, 'relayer': relayer,
                'count': 0, 'last_ts': now, 'last_height': None}
        if e is not None:
            e['count'] += 1
            e['last_ts'] = now
            e['last_height'] = len(chain.blocks)
    except Exception:
        pass


# 2026-12-27: cap on any POST body, refused with 413 before it is read.
# The largest legitimate body is about 2 KB: nodes/register truncates its
# miner list at 2000 characters, an inference request carries a 784-byte
# input as hex (1.6 KB), and the firmware's largest POST buffer is 1600
# bytes. 64 KiB is roughly 30x that. It is deliberately small rather than
# round and huge: validate_address() decodes base58 in quadratic time
# (about 0.5 s of CPU for a 64 KiB argument), so this cap is also what
# bounds that cost per request.
MAX_POST_BODY_BYTES = 64 * 1024

from http.server import HTTPServer, ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

# Add parent dir to path
import sys
sys.path.insert(0, os.path.dirname(__file__))

from quartz.blockchain import (
    Block, BlockHeader, Transaction, compute_merkle_root,
    get_block_reward, get_miner_reward, get_dev_fund_reward,
    HEADER_SIZE, BLOCK_TIME, RETARGET_PERIOD,
    retarget_difficulty_bits as _retarget_bits,
    derive_chain_difficulty,
)
from quartz.crystal_hash import crystal_hash_verify, check_difficulty, bits_to_target
from quartz.crypto import (create_new_wallet, public_key_to_address,
                           sign_message, verify_signature, validate_address)

# Consensus engine
from quartz.consensus import (
    ConsensusEngine, UTXOSet, UTXO, Mempool,
    validate_transaction, validate_block, apply_block, set_device_keys,
    MAX_BLOCK_TXS, MAX_BLOCK_SIZE, TX_DATA_LIMIT, MIN_RELAY_FEE,
    timelock_enabled, timelock_status,
    FREEZE_GUARD_STALL_MULTIPLE, FREEZE_GUARD_MIN_INTERVAL_S,
)
from quartz.qip0001 import encode_receipt, bits_from_receipt  # QIP-0001

# 2026-12-13 storage port: SQLite persistence lane (QUARTZ_STORAGE=sqlite)
from quartz.sqlite_store import (
    SQLiteChainStore, LazyBlockList, tx_from_disk_dict,
)

# VD-3 (2026-12-18): the testnet profile is REGISTERED in quartz/params.py —
# profile-carried constants (fast PoW) are applied FROM the registry by
# apply_profile() below, not patched ad-hoc. verify_pinned() refuses to
# boot if any runtime constant drifts from the registry. Env may select a
# profile (QUARTZ_NETWORK) but never override a pinned value;
# consensus-affecting env vars surface as explicit divergences (printed +
# served at /api/v1/params) instead of being silent.
from quartz.params import (
    active_network, apply_profile, check_env_divergences,
    effective_params, params_hash, verify_pinned,
)

NETWORK = active_network()
ENV_DIVERGENCES = check_env_divergences(NETWORK)
try:
    PARAMS_HASH = verify_pinned(NETWORK)
except RuntimeError as _e:
    raise SystemExit(f"❌ {_e}")
TESTNET_DIFFICULTY = 16                    # boot bits — pinned genesis target
TESTNET_BLOCK_TIME = 30                    # 30s testnet blocks — pinned profile
for _d in ENV_DIVERGENCES:
    print(f"⚠️ VD-3 consensus divergence: {_d['var']}={_d['value']} — {_d['impact']}",
          flush=True)
print(f"📌 VD-3 pinned params OK — network={NETWORK} hash={PARAMS_HASH[:16]}…",
      flush=True)
_GENESIS_SPEC = effective_params(NETWORK)['genesis']
GENESIS_TIMESTAMP = _GENESIS_SPEC['timestamp']
GENESIS_DIFFICULTY = _GENESIS_SPEC['difficulty_target']
assert TESTNET_DIFFICULTY == GENESIS_DIFFICULTY, (
    "VD-3: boot difficulty must equal the pinned genesis target")
assert TESTNET_BLOCK_TIME == effective_params(NETWORK)['block_time'], (
    "VD-3: TESTNET_BLOCK_TIME must equal the pinned profile block_time")


def freeze_guard_next_bits(current_bits: int, tip_timestamp: int, now: float,
                           target_block_time: int, last_descend: float,
                           min_interval_s: float = FREEZE_GUARD_MIN_INTERVAL_S,
                           stall_multiple: int = FREEZE_GUARD_STALL_MULTIPLE) -> int:
    """Emergency stall backstop — RESPECIFIED 2026-12-15 (Review 03 §05).

    The TRIGGER is necessarily wall-clock: a stall is the real-time
    ABSENCE of blocks, which no chain datum can express. The RESPONSE is
    now fixed-step and chain-visible: −1 bit per min_interval_s while the
    tip stays older than stall_multiple × target block time, clamp [1,32]
    — no shape-dependent floor (the old −2-with-floor-13 mutation was
    untestable and unreproducible by an independent replayer). The next
    block mined under the descended bits carries them in its header, so
    the descent becomes chain data and the work-rate controller re-steers
    once blocks resume.

    Constants come from quartz.consensus (2026-12-19, single source of
    truth): this live descent and the replay-side acceptance
    (max_guard_descent_bits) can never drift — every descent the seed
    performs is one other nodes accept.

    Returns the descended bits value, or None when no descent is due.
    """
    tip_age = now - tip_timestamp
    if tip_age <= stall_multiple * target_block_time:
        return None
    if current_bits <= 1:
        return None
    if now - last_descend < min_interval_s:
        return None
    return max(1, min(32, int(current_bits)) - 1)

# ESP-NOW mesh relay edges (2026-12-13): observed (finder, relayer) pairs
# for the network graph — "who moved whose work recently". Recorded when a
# mesh-relayed submission content-matches a served template; TTL'd to the
# live window, pruned on insert, TTL-filtered at serve. Observed-at-node
# only: finds that die inside the mesh never reach a node.
_MESH_EDGE_TTL_S = 900
_MESH_EDGE_MAX = 600

DATA_DIR = os.path.join(os.path.dirname(__file__), 'testnet-data')
CHAIN_FILE = os.path.join(DATA_DIR, 'chain.json')
PENDING_MSGS_FILE = os.path.join(DATA_DIR, 'pending_msgs.json')
NODES_FILE = os.path.join(DATA_DIR, 'nodes.json')
ADJ_LOG = os.path.join(DATA_DIR, 'adjustments.jsonl')
ADJ_EVENTS = collections.deque(maxlen=400)


def _log_adj(ev):
    """Controller decision log (Jaroslav Review 02 rollout step 1): every
    difficulty-touching decision lands here — JSONL on disk + bounded ring
    in memory, served at /api/v1/nodes/adjustments."""
    ev['ts'] = int(time.time())
    ADJ_EVENTS.append(ev)
    try:
        with open(ADJ_LOG, 'a') as f:
            f.write(json.dumps(ev) + '\n')
    except Exception:
        pass


def _miner_key_out(k):
    """miner_last_mined keys are 6-byte miner_ids — JSON-safe hex for the
    sqlite meta table (the json lane never persisted this dict)."""
    return k.hex() if isinstance(k, (bytes, bytearray)) else k


def _miner_key_in(k):
    """Inverse of _miner_key_out: 12-hex strings restore as the original
    bytes miner_id; anything else passes through unchanged."""
    try:
        if isinstance(k, str) and len(k) == 12:
            return bytes.fromhex(k)
    except ValueError:
        pass
    return k


def _shadow_work_rate(chain):
    """Jaroslav Review 02 §03B — work-rate controller, SHADOW mode only
    (never touches consensus). 20 completed intervals, 600s minimum
    adjustment interval, 0.75-bit hysteresis, max 1 bit per change.
    Float math is fine for observation; consensus activation must move
    to integer/rational comparisons per the report's caveat."""
    blocks = chain.blocks
    if len(blocks) < 21:
        return None
    hist = blocks[-21:]
    bits_seq = [b.header.difficulty_target for b in hist]
    ts_seq = [b.header.timestamp for b in hist]
    W = sum(2 ** b for b in bits_seq[1:])
    T = ts_seq[-1] - ts_seq[0]
    if T <= 0:
        return None
    desired = math.log2(30.0 * W / T)
    bits = bits_seq[-1]
    last_change_ts = None
    for i in range(len(bits_seq) - 1, 0, -1):
        if bits_seq[i] != bits_seq[i - 1]:
            last_change_ts = ts_seq[i]
            break
    # None = no bits transition inside the observed window → the minimum
    # interval has effectively passed (≥20 blocks since the last change).
    ago = None if last_change_ts is None else max(0, int(ts_seq[-1] - last_change_ts))
    base = {'bits': bits,
            'desired_bits_x100': int(round(desired * 100)),
            'work_rate_h_x100': int(round(W / float(T) * 100)),
            'last_change_ago_s': ago}
    if ago is not None and ago < 600:
        base.update({'decision': 'hold', 'reason': 'min-interval'})
        return base
    if desired > bits + 0.75:
        base.update({'decision': '+1', 'shadow_bits': min(32, bits + 1)})
    elif desired < bits - 0.75:
        base.update({'decision': '-1', 'shadow_bits': max(1, bits - 1)})
    else:
        base.update({'decision': 'hold'})
    return base


# === 2026-12-16: Equal-race per-miner difficulty calibration (Kolka) ===
# Norman-approved 2026-12-15 ("Ok work on both") + 2026-12-16 ("Yes please").
# Spec: workspace/docs/quartz-equal-race-fairness.md
# Modes (env QUARTZ_EQUAL_RACE): off | shadow (compute+log only) | on
#   Per-miner target_bits served at /mining/work; submit validation is
#   already per-job; the adopt path passes the served bits as the
#   expected difficulty. The 30/h accepted-block cap stays the backstop.
QUARTZ_EQUAL_RACE = os.environ.get('QUARTZ_EQUAL_RACE', 'shadow')
CALIB_DELTA_FLOOR = -4    # never easier than default-4 (difficulty-dump guard)
CALIB_DELTA_CEIL = 8      # never harder than default+8
CALIB_MAX_STEP = 1        # damping: ±1 bit per served job (withholding guard)
CALIB_HALFLIFE_S = 300.0  # measured-rate EMA halflife


def _calib_state(chain):
    st = getattr(chain, '_calib', None)
    if st is None:
        st = chain._calib = {}
    return st


def _calib_update_rate(chain, addr_key, job_bits, solve_s):
    """Landed-solve rate measurement: a miner that solved a bits-b job in
    t seconds ran at ≈ 2^b / t H/s. Time-weighted EMA per identity.
    Self-reported hashrate is NEVER used for calibration.

    QIP-0001: also records the EMA-update metadata the receipt commits
    (alpha_q = update weight ×255, window_s = time since the previous
    landed solve) — chain-visible calibration provenance."""
    if solve_s <= 0.05:
        solve_s = 0.05
    rate = float(1 << max(1, min(32, int(job_bits)))) / solve_s
    st = _calib_state(chain)
    ent = st.get(addr_key)
    now = time.time()
    if ent is None:
        ent = st[addr_key] = {'rate': rate, 'solved': 0, 'ts': now,
                              'last_served': None,
                              'alpha_q': 255, 'window_s': 0}
    else:
        a = 0.5 ** ((now - ent['ts']) / CALIB_HALFLIFE_S)
        ent['rate'] = a * ent['rate'] + (1.0 - a) * rate
        ent['alpha_q'] = int(round(255.0 * (1.0 - a)))
        ent['window_s'] = int(min(0xFFFF, max(0, now - ent['ts'])))
        ent['ts'] = now
    ent['solved'] += 1
    return ent


def calib_target_bits(chain, miner_addr, default_bits):
    """Per-miner target bits (equal-race). Returns (bits, info or None).
    info is None while the miner has no landed-solve history — those
    miners start at the aggregate default and converge in 2-3 jobs.
    T_miner = BLOCK_INTERVAL_TARGET_S × N_active: each of N active miners
    expects one win per N×30s, so the AGGREGATE block rate stays 30s."""
    key = (miner_addr or '').encode()[:6].hex()
    ent = _calib_state(chain).get(key)
    if ent is None or ent['solved'] < 1:
        return default_bits, None
    # 2026-12-21: age the EMA at READ time. The old code only decayed the
    # rate inside _calib_update_rate (on landed solves), so a miner with a
    # stale/inflated rate (e.g. one near-zero solve window) that then stops
    # winning was locked out forever: hard bits -> no wins -> no decay.
    # Decay is computed from the last-solve timestamp and NEVER stored, so
    # repeated reads can't over-decay. A quiet miner drifts back toward the
    # aggregate default (floor default-4) within a few halflives and the
    # next honest solve re-measures its rate.
    eff_rate = ent['rate'] * (0.5 ** ((time.time() - ent['ts']) / CALIB_HALFLIFE_S))
    n_act = max(2, chain._active_miner_count())
    # QIP-0001 (2026-12-21): quantize the rate FIRST and compute bits from
    # the quantized value — the committed rate_q must reproduce the
    # decision exactly (serve-time == replay-time, same float ops on the
    # same integers).
    rate_q = max(0, min(0xFFFFFFFF, int(round(eff_rate * 256))))
    want = bits_from_receipt(rate_q, n_act, default_bits, TESTNET_BLOCK_TIME)
    want = max(default_bits + CALIB_DELTA_FLOOR,
               min(default_bits + CALIB_DELTA_CEIL, want))
    # QIP-0001 damping: last_served is the miner's most recent PRIOR
    # RECEIPT on-chain (job_bits of its last committed receipt) — NOT the
    # runtime serve state. A replayer sees the same damping input the
    # server used; unserved jobs no longer skew the ±1 step rule.
    last = None
    try:
        _cons = getattr(chain, 'consensus', None)
        if _cons is not None and miner_addr:
            last = getattr(_cons, '_receipt_index', {}).get(miner_addr)
    except Exception:
        last = None
    if last is not None:
        # 2026-12-19: step-smoothing operates INSIDE the calibration
        # window, never outside it. The old order (window clamp, then a
        # free step-clamp) let a stale last_served drag the served bits
        # below default−4 after a fast runtime climb — served bits left
        # the accept window and the block was born invalid on every
        # other node (the h9106-class "13 outside [16, 28]" rejects).
        want = max(last - CALIB_MAX_STEP, min(last + CALIB_MAX_STEP, want))
        want = max(default_bits + CALIB_DELTA_FLOOR,
                   min(default_bits + CALIB_DELTA_CEIL, want))
    ent['last_served'] = want
    info = {'addr': key, 'rate_hps': round(ent['rate'], 1),
            'want_bits': want, 'default_bits': default_bits,
            'n_active': n_act, 'solved': ent['solved'],
            # QIP-0001 receipt inputs (chain-visible provenance)
            'rate_q': rate_q,
            'window_s': int(ent.get('window_s', 0)),
            'alpha_q': int(ent.get('alpha_q', 255)),
            'job_bits': want,
            'last_served_src': ('chain' if last is not None else 'none')}
    return want, info


def _load_node_registry():
    """Anonymous node-beacon registry for the public network graph.
    Self-reported {node_id, role, height}; node_id is a random per-node
    hex tag — no identity, no IPs stored anywhere."""
    try:
        with open(NODES_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def _save_node_registry(reg):
    try:
        _tmp = NODES_FILE + '.tmp'
        with open(_tmp, 'w') as f:
            json.dump(reg, f)
        os.replace(_tmp, NODES_FILE)
    except Exception:
        pass

# Dev fund wallet (persistent)
DEV_WALLET_FILE = os.path.join(DATA_DIR, 'dev-wallet.json')

# Simulated ESP32 miners (for demo — real testnet uses real ESP32s)
DEMO_MINERS = [
    {"id": bytes([0xAA, 0xBB, 0xCC, 0x01, 0x00, 0x01]), "name": "heltec-001"},
    {"id": bytes([0xAA, 0xBB, 0xCC, 0x01, 0x00, 0x02]), "name": "tdisplay-001"},
    {"id": bytes([0xAA, 0xBB, 0xCC, 0x01, 0x00, 0x03]), "name": "tdisplay-002"},
    {"id": bytes([0xAA, 0xBB, 0xCC, 0x01, 0x00, 0x04]), "name": "m5stack-001"},
    {"id": bytes([0xAA, 0xBB, 0xCC, 0x01, 0x00, 0x05]), "name": "heltec-002"},
]

# Real hardware miners — every coinbase earned on real work. address =
# live payout wallet (miner_id is the board's MAC-derived device id).
REAL_MINERS = [
    {"id": bytes([0x51, 0x71, 0x38, 0x32, 0x4D, 0x76]), "name": "esp32c3-001",
     "address": "Qq82MvBbjUwhQ3BjD7Z9Rs8XGSc1JZmWgi"},
    {"id": bytes([0x52, 0x32, 0x32, 0x36, 0x73, 0x39]), "name": "esp32c3-002",
     "address": "R226s94zpHFzZwaRr3dnv9usBooC4YDsFd"},
]


# ============================================================
# Message data-carrier helpers
#
# Messages (incl. NAME:REGISTER name-registry entries) are confirmed
# inside block transactions as zero-value data carriers. The payload
# is a compact JSON envelope so confirmed messages stay
# self-describing on-chain:
#   {"f":"<from>","t":"<to>","x":"<text>"}
# ============================================================

def _msg_entry_to_tx(entry: dict) -> Transaction:
    """Build the on-chain data-carrier tx for a pending message entry."""
    envelope = json.dumps(
        {"f": entry.get('from', ''), "t": entry.get('to', ''),
         "x": entry.get('text', '')},
        separators=(',', ':'), ensure_ascii=False,
    ).encode('utf-8')
    return Transaction(version=1, inputs=[], outputs=[], data=envelope)


def _parse_msg_envelope(data: bytes):
    """Decode a carrier payload → (from, to, text).

    Falls back to plain-text semantics for non-envelope data.
    """
    try:
        env = json.loads(data.decode('utf-8'))
        if isinstance(env, dict) and 'x' in env:
            return (str(env.get('f', '')), str(env.get('t', '')),
                    str(env.get('x', '')))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        pass
    return ('', '', data.decode('utf-8', errors='replace'))


def _block_from_disk_dict(bd: dict) -> Block:
    """Reconstruct a Block from its chain.json/dict serialization.
    Shared by load() and p2p incremental sync — one parser, two sources."""
    header = BlockHeader(
        version=bd['header']['version'],
        prev_block_hash=bytes.fromhex(bd['header']['prev_block_hash']),
        merkle_root=bytes.fromhex(bd['header']['merkle_root']),
        timestamp=bd['header']['timestamp'],
        difficulty_target=bd['header']['difficulty_target'],
        nonce=bd['header']['nonce'],
        miner_id=bytes.fromhex(bd['header']['miner_id']),
    )
    transactions = []
    for td in bd.get('txs', []):
        inputs = [
            (
                bytes.fromhex(ti['prev_hash']),
                ti['idx'],
                bytes.fromhex(ti['sig']),
                bytes.fromhex(ti['pubkey']),
            )
            for ti in td.get('inputs', [])
        ]
        outputs = [
            (to['amount'], bytes.fromhex(to['script']))
            for to in td.get('outputs', [])
        ]
        transactions.append(Transaction(
            version=td.get('version', 1),
            inputs=inputs,
            outputs=outputs,
            locktime=td.get('locktime', 0),
            data=bytes.fromhex(td.get('data', '')),
        ))
    return Block(header=header, transactions=transactions)


def _block_to_disk_dict(block: Block) -> dict:
    """Serialize a Block exactly like chain.json stores it (the inverse of
    _block_from_disk_dict — used by /api/v1/blocks/since for p2p sync)."""
    return {
        "header": {
            "version": block.header.version,
            "prev_block_hash": block.header.prev_block_hash.hex(),
            "merkle_root": block.header.merkle_root.hex(),
            "timestamp": block.header.timestamp,
            "difficulty_target": block.header.difficulty_target,
            "nonce": block.header.nonce,
            "miner_id": block.header.miner_id.hex(),
        },
        "txs": [
            {
                "version": tx.version,
                "inputs": [
                    {"prev_hash": ph.hex(), "idx": idx, "sig": sig.hex(), "pubkey": pk.hex()}
                    for ph, idx, sig, pk in tx.inputs
                ],
                "outputs": [
                    {"amount": amt, "script": script.hex()}
                    for amt, script in tx.outputs
                ],
                "locktime": tx.locktime,
                "data": tx.data.hex(),
            }
            for tx in block.transactions
        ],
    }


class QuartzChain:
    """Blockchain with persistence (chain.json or chain.db)."""

    def __init__(self):
        # 2026-12-13 storage port — QUARTZ_STORAGE picks the persistence
        # lane:
        #   json   (default) legacy chain.json full rewrite — unchanged
        #   sqlite         chain.db — blocks written through on every
        #                  acceptance, small state dumped on the same
        #                  save() cadence, blocks served to RAM on demand
        #                  via LazyBlockList (the Pi RSS win)
        # chain.json is never modified or removed in sqlite mode — it
        # remains the one-env-var rollback lane.
        self._storage_mode = (os.environ.get('QUARTZ_STORAGE', 'json')
                              .strip().lower() or 'json')
        if self._storage_mode not in ('json', 'sqlite'):
            raise SystemExit("QUARTZ_STORAGE must be 'json' or 'sqlite' "
                             f"(got {self._storage_mode!r})")
        self._db_path = os.path.join(DATA_DIR, 'chain.db')
        self._db_existed = os.path.exists(self._db_path)  # BEFORE open —
        # _init_sqlite_store creates the file, and the existed-check below
        # must see the PRE-boot state (empty db = fresh chain, not a load)
        if self._storage_mode == 'sqlite':
            self._init_sqlite_store()
            self.blocks = LazyBlockList(self._store)
        else:
            self.blocks = []
        self.mempool = []
        self._save_lock = threading.Lock()  # mining thread + HTTP threads race otherwise
        # 2026-12-13 cadence/adoption-integrity fix: one lock guarding BOTH
        # the /mining/work template-build span and the /mining/submit adopt
        # span. Without it a poll could build a template from a half-adopted
        # tip (serving stale work), and two concurrent submits (finder +
        # mesh relays) could race chain state. Lock order:
        # _tpl_build_lock -> _save_lock (never the reverse).
        self._tpl_build_lock = threading.Lock()
        # 2026-12-08 async persistence: chain.json passed 290MB and the
        # synchronous save inside block acceptance made every submit take
        # 6-10s — beyond ESP32 firmware HTTP timeouts (GitHub issue #1).
        # save() now only marks dirty; a single daemon writer serializes
        # and atomically writes in the background. Clear-before-write
        # ordering means mutations during a write are caught by the next
        # cycle, so nothing is lost. SIGTERM flushes (see main()), so
        # normal restarts lose nothing; only a hard kill can drop the
        # last few seconds of chain — acceptable on testnet.
        self._save_dirty = threading.Event()
        self._save_writer_started = False
        self._ensure_save_writer()
        self.known_miners = set()
        self.first_mined = {}
        self.balances = {}  # address -> balance (in sats)
        self.dev_wallet = None
        self.current_difficulty = TESTNET_DIFFICULTY
        self.miner_last_mined = {}  # miner_id -> last block timestamp (activity tracking)

        os.makedirs(DATA_DIR, exist_ok=True)

        # Load or create dev wallet. On dependency-light standby boxes
        # (e.g. a Raspberry Pi without PyNaCl) wallet CREATION is impossible
        # — every consumer already guards on dev_wallet being None, so boot
        # in watch-only mode rather than crash-looping the service.
        if os.path.exists(DEV_WALLET_FILE):
            with open(DEV_WALLET_FILE) as f:
                self.dev_wallet = json.load(f)
        elif os.environ.get('QUARTZ_DEV_WALLET') == '1':
            try:
                self.dev_wallet = create_new_wallet()
                with open(DEV_WALLET_FILE, 'w') as f:
                    json.dump(self.dev_wallet, f, indent=2)
            except NotImplementedError as e:
                self.dev_wallet = None
                print(f"⚠️ Dev wallet not created ({e}) — running watch-only. "
                      f"Standby duty unaffected; install PyNaCl for signing.",
                      flush=True)
        else:
            # Dev fund is OPT-IN (QUARTZ_DEV_WALLET=1). Default: no dev
            # wallet — 100% of rewards go to miners and total supply equals
            # height × block reward exactly (see tokenomics: no premine).
            self.dev_wallet = None
            print("💰 Dev fund disabled (no dev-wallet.json, QUARTZ_DEV_WALLET unset) "
                  "— 100% miner rewards", flush=True)

        # Load or create chain (record whether this is an existing chain:
        # a mid-chain covenant activation must lock only NEW founder
        # coins, never historical ones)
        _chain_existed = os.path.exists(CHAIN_FILE) or (
            self._storage_mode == 'sqlite' and self._db_existed)
        if _chain_existed:
            self.load()
        else:
            self.mine_genesis()

        # Initialize consensus engine (builds UTXO set from chain)
        # Founder timelock covenant (P0-1): activate by setting
        # QUARTZ_FOUNDER_ADDRESSES (comma-separated wallet addresses) —
        # coinbase outputs paying those addresses are then consensus-
        # locked for 2 years. Unset on today's testnet (rule inert).
        founder_addrs = [
            a.strip() for a in
            os.environ.get('QUARTZ_FOUNDER_ADDRESSES', '').split(',')
            if a.strip()
        ]
        self.consensus = ConsensusEngine(
            blocks=self.blocks,
            balances=self.balances,
            current_difficulty=self.current_difficulty,
            block_time=TESTNET_BLOCK_TIME,
            retarget_period=RETARGET_PERIOD,
            founder_addresses=founder_addrs or None,
            # Fresh chain: covenant from genesis (mainnet case). Existing
            # chain: activate at the current tip — locks only new coins,
            # on this node AND on every rebuild (activation height is
            # consensus config, persisted via env on restart).
            founder_activation_height=(
                (len(self.blocks) - 1) if (_chain_existed and founder_addrs)
                else 0),
        )
        if founder_addrs:
            _st = timelock_status()
            print(f"\U0001f512 Founder timelock COVENANT ACTIVE: {len(founder_addrs)} "
                  f"address(es) — mined coins locked {_st['blocks']:,} blocks "
                  f"(2 years), from height {_st['activation_height']}", flush=True)
        # Synthetic UTXOs (faucet / legacy-balance mints) are not in any
        # block, so the engine's replay doesn't include them — re-add.
        self.synthetic_utxos = getattr(self, 'synthetic_utxos', [])
        for u in self.synthetic_utxos:
            self.consensus.utxo_set.add(UTXO(
                txid=bytes.fromhex(u['txid']),
                index=u['index'],
                amount=u['amount'],
                script_pubkey=bytes.fromhex(u['script']),
                created_height=u.get('created_height', 0),
            ))
        if self.synthetic_utxos:
            print(f"🪙 Restored {len(self.synthetic_utxos)} synthetic UTXOs (faucet)")
        # Sync legacy mempool to consensus mempool
        for tx in self.mempool:
            self.consensus.mempool.add(tx, self.consensus.utxo_set)

        # 2026-12-15 (Review 03 §04 P0-2): reconcile derived balances
        # against the canonical block list — replay any span the last
        # state dump missed (crash between block append and dump).
        # Additive: only consensus-derivable credits/transfers are
        # replayed; v1/synthetic overlays in the dump are preserved.
        _brf = getattr(self, '_balances_replay_from', None)
        if _brf is not None:
            _replay_to = len(self.blocks) - 1
            self.consensus.reconcile_state_from_chain(from_height=int(_brf))
            print(f"⚖️ balances reconciled from chain "
                  f"(replayed blocks {int(_brf) + 1}..{_replay_to})", flush=True)

    def _init_sqlite_store(self):
        """Open chain.db; auto-migrate chain.json when present (fresh flip
        or pi-bundle bootstrap). Migration runs into a temp DB and is
        swapped in atomically — a crash mid-migration leaves chain.json
        untouched and chain.db absent, and the next boot just retries.
        chain.json itself is NEVER modified or removed (rollback lane)."""
        migrated = False
        if (not os.path.exists(self._db_path)
                and os.path.exists(CHAIN_FILE)):
            _t0 = time.time()
            with open(CHAIN_FILE) as f:
                _data = json.load(f)
            _tmp = SQLiteChainStore(self._db_path + '.migrating')
            try:
                _n = _tmp.import_snapshot(_data)
                _tmp.checkpoint()
            finally:
                _tmp.close()
            os.replace(self._db_path + '.migrating', self._db_path)
            migrated = True
            print(f"🗄️  Migrated chain.json → chain.db: {_n} blocks in "
                  f"{time.time() - _t0:.1f}s (chain.json kept as rollback lane)",
                  flush=True)
        self._store = SQLiteChainStore(self._db_path)
        if migrated:
            print(f"🗄️  chain.db: {os.path.getsize(self._db_path) / 1e6:.1f} MB "
                  f"on disk, {self._store.block_count} blocks", flush=True)

    def mine_genesis(self):
        """Mine the genesis block."""
        print("⛏️  Mining genesis block...")

        genesis = Block.create_genesis(
            timestamp=GENESIS_TIMESTAMP,
            difficulty_target=GENESIS_DIFFICULTY)
        # VD-3: deterministic genesis — pinned timestamp + pinned target,
        # no wall-clock, no env. Two fresh boots on the same profile produce
        # byte-identical genesis headers.

        # Genesis coinbase — 2026-12-18 (Norman): the 50 QZ premine is
        # allocated to the faucet wallet — live on testnet and pinned for
        # mainnet via the VD-3 genesis spec ('coinbase': 'faucet'). The
        # spec gates the mint: a pinned premine without a dev/faucet
        # wallet fails loudly at fresh boot — never silently produce a
        # no-premine genesis against the pin. v3 pays the wallet DIRECTLY
        # (payout_addr) — the legacy sha256(miner_id) script was
        # unspendable by any wallet.
        if _GENESIS_SPEC.get('coinbase') == 'faucet':
            if not self.dev_wallet:
                raise RuntimeError(
                    "genesis pin requires a dev/faucet wallet for the 50 QZ "
                    "premine (set QUARTZ_DEV_WALLET=1 or provide dev-wallet.json)")
            coinbase = Transaction.coinbase(
                b'\x00' * 6, INITIAL_GENESIS_REWARD, 0,
                payout_addr=self.dev_wallet['address'])
            genesis.transactions = [coinbase]
        genesis.build_header()

        # Mine with low difficulty for fast testnet genesis
        target = int.from_bytes(bits_to_target(TESTNET_DIFFICULTY), 'big')
        while True:
            header_hash = genesis.header.hash
            header_int = int.from_bytes(header_hash, 'big')
            if header_int < target:
                break
            genesis.header.nonce += 1
            if genesis.header.nonce % 100000 == 0:
                print(f"  ...tried {genesis.header.nonce} nonces")

        self.blocks.append(genesis)

        # Credit the genesis coinbase (faucet pre-allocation) to the balances
        # dict — the consensus engine's UTXO rebuild (post-init) picks the
        # genesis coinbase up from the block list. (The first attempt here
        # referenced self.consensus before it existed — crash-loop, fixed.)
        if genesis.transactions:
            gcb = genesis.transactions[0]
            for gamt, gscript in gcb.outputs:
                gaddr = gscript.decode('utf-8', errors='ignore')
                self.balances[gaddr] = self.balances.get(gaddr, 0) + gamt

        print(f"✅ Genesis block mined!")
        print(f"   Hash: {genesis.header.hash.hex()[:32]}...")
        print(f"   Nonce: {genesis.header.nonce}")
        print(f"   Time: {time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(genesis.header.timestamp))}")
        self.save()

    def mine_block(self, miner_id: bytes, miner_name: str = "", miner_addr: str = None):
        """Mine a new block (simulated ESP32 mining).

        miner_addr: real wallet address (Qk.../Qw...) to credit the reward to.
        When omitted (simulated fleet), falls back to the synthetic
        sha256(miner_id) address as before.
        """
        height = len(self.blocks)
        prev_block = self.blocks[-1]

        # Calculate reward
        miner_reward = get_miner_reward(height)
        dev_reward = get_dev_fund_reward(height)

        # Early adopter tracking (2x reward bonus removed — it violated
        # coinbase validation: coinbase output must not exceed subsidy+fees)
        if miner_id not in self.known_miners:
            self.known_miners.add(miner_id)
            self.first_mined[miner_id] = time.time()
            print(f"🎉 New miner joined! {miner_name or miner_id.hex()}")
        self.miner_last_mined[miner_id] = time.time()

        # Build block (miner_id stored in block body — not part of the
        # 80-byte hashed header, so attribution doesn't affect PoW)
        header = BlockHeader(
            version=1,
            prev_block_hash=prev_block.header.hash,
            timestamp=int(time.time()),
            difficulty_target=self.consensus.current_difficulty,
            miner_id=miner_id[:6],
        )

        # Select mempool txs through consensus engine (height = block
        # being built, so spend floors — covenant/maturity — are checked
        # at the height the txs would confirm)
        selected_txs = self.consensus.mempool.select_for_block(
            self.consensus.utxo_set, height=height)

        # Attach pending messages as zero-fee data-carrier txs, filling
        # whatever block slots remain (oldest first). These are the
        # messaging / IoT / name-registry carriers.
        msg_txs = []
        if not hasattr(self, '_pending_msgs'):
            self._pending_msgs = []
        for entry in list(self._pending_msgs):
            if len(selected_txs) + len(msg_txs) + 1 >= MAX_BLOCK_TXS:
                break
            tx = _msg_entry_to_tx(entry)
            if any(t.txid == tx.txid for t in msg_txs):
                continue  # dedupe identical messages within a block
            msg_txs.append(tx)

        # Calculate total fees from selected txs
        total_fees = 0
        for tx in selected_txs:
            _, fee, _, _, _ = validate_transaction(tx, self.consensus.utxo_set, height=height)
            total_fees += fee

        # Coinbase transaction (reward + fees)
        # Coinbase v2: when the miner gave a wallet address, pay it
        # DIRECTLY in the coinbase script (self-contained blocks — any
        # node can derive balances from block data) with the dev-fund
        # share as a second output. Without an address (synthetic fleet
        # miners) keep the legacy v1 single-output form.
        dev_addr = self.dev_wallet['address'] if self.dev_wallet else None
        if miner_addr and dev_addr:
            coinbase = Transaction.coinbase(miner_id, miner_reward + total_fees,
                                            height, payout_addr=miner_addr,
                                            dev_reward=dev_reward,
                                            dev_addr=dev_addr)
        elif miner_addr:
            coinbase = Transaction.coinbase(
                miner_id, miner_reward + dev_reward + total_fees, height,
                payout_addr=miner_addr)
        else:
            coinbase = Transaction.coinbase(
                miner_id, miner_reward + dev_reward + total_fees, height)
        block = Block(header=header, transactions=[coinbase] + selected_txs + msg_txs)
        block.build_header()

        # Mine (simulated — real ESP32 would do CrystalHash)
        # bits_to_target = shared encoding (leading-zero-bits: 2^(256-b)),
        # same function consensus validates against.
        target = int.from_bytes(
            bits_to_target(self.consensus.current_difficulty), 'big')
        attempts = 0
        while True:
            header_hash = block.header.hash
            header_int = int.from_bytes(header_hash, 'big')
            if header_int < target:
                break
            block.header.nonce += 1
            attempts += 1
            if attempts > 500000:
                # Reset timestamp if taking too long
                block.header.timestamp = int(time.time())
                block.header.nonce = 0
                attempts = 0

        # Accept block through consensus engine (validates + updates UTXO set)
        is_valid, reason = self.consensus.accept_block(block)
        if not is_valid:
            print(f"❌ Block REJECTED by consensus: {reason}")
            # 2026-08-31 stall fix: a single invalid tx must never wedge the
            # block pipeline forever. If consensus pins a specific tx
            # ("tx N: ..."), evict it from the mempool so the next template
            # builds without it. (Incident: 7-min chain stall, block 13799.)
            try:
                import re as _re
                m = _re.match(r"tx (\d+)", str(reason))
                if m:
                    idx = int(m.group(1))
                    btxs = getattr(block, 'transactions', None) or getattr(block, 'txs', None) or []
                    if 0 <= idx < len(btxs):
                        # v2026-09-02: evict the flagged tx AND every pool tx
                        # spending the same outpoints. Evicting only
                        # block.transactions[idx] deterministic­ally picked the
                        # same victim every time (equal fees) while its
                        # conflicting sibling stayed in the pool — the
                        # reject/evict loop then repeated for every re-broadcast
                        # (9 consecutive rejections, 2026-09-02 03:44–03:56).
                        bad_tx = btxs[idx]
                        bad_outpoints = {(ph, i2) for ph, i2, _s, _p in bad_tx.inputs}
                        evicted = []
                        for entry in self.consensus.mempool.list_txs():
                            if entry.tx.txid == bad_tx.txid or (entry.spends & bad_outpoints):
                                evicted.append(entry.tx.txid)
                        for t_txid in evicted:
                            self.consensus.mempool.remove(t_txid)
                        evict_set = set(evicted)
                        self.mempool = [t for t in self.mempool
                                        if getattr(t, 'txid', None) not in evict_set]
                        self.save()
                        print(f"🧹 Evicted {len(evicted)} poison tx(s) from mempool — next block skips them")
            except Exception as ev:
                print(f"🧹 Poison-tx eviction failed: {ev}")
            return block  # return the block anyway for API compat

        # Balance credits: v2 coinbases (any payout_addr) were already
        # credited from block data by consensus._update_balances
        # (accept_block). Only pure-v1 blocks need the legacy manual credit.
        if not miner_addr:
            credit_addr = hashlib.sha256(miner_id).hexdigest()[:34]
            self.balances[credit_addr] = self.balances.get(credit_addr, 0) + miner_reward
            if dev_reward > 0 and self.dev_wallet:
                dev_addr = self.dev_wallet['address']
                self.balances[dev_addr] = self.balances.get(dev_addr, 0) + dev_reward

        # Sync difficulty from consensus engine
        self.current_difficulty = self.consensus.current_difficulty

        # Update legacy mempool (remove confirmed txs)
        confirmed_txids = {tx.txid for tx in block.transactions}
        self.mempool = [tx for tx in self.mempool if tx.txid not in confirmed_txids]

        # Drop synthetic (faucet) UTXOs that were spent in this block
        if getattr(self, 'synthetic_utxos', None):
            live = self.consensus.utxo_set
            self.synthetic_utxos = [
                u for u in self.synthetic_utxos
                if live.has(bytes.fromhex(u['txid']), u['index'])
            ]

        # Drain the pending-message queue: carriers included in this
        # block are now confirmed inside a block transaction.
        confirmed_msg_count = 0
        if msg_txs:
            with self._save_lock:
                included = {tx.txid for tx in msg_txs}
                before = len(self._pending_msgs)
                self._pending_msgs = [
                    m for m in self._pending_msgs
                    if _msg_entry_to_tx(m).txid not in included
                ]
                confirmed_msg_count = before - len(self._pending_msgs)
                if confirmed_msg_count:
                    self.save_pending_msgs()

        print(f"⛏️  Block #{height} mined by {miner_name or miner_id.hex()}")
        print(f"   Hash: {block.header.hash.hex()[:16]}...")
        print(f"   Nonce: {block.header.nonce} (attempts: {attempts})")
        print(f"   Reward: {miner_reward / 1e8:.1f} QZ → miner, {dev_reward / 1e8:.1f} QZ → dev fund, {total_fees / 1e8:.4f} QZ fees")
        print(f"   Total supply: {sum(self.balances.values()) / 1e8:.1f} QZ")
        print(f"   Mempool: {self.consensus.mempool.size()} txs, UTXOs: {len(self.consensus.utxo_set)}")
        if confirmed_msg_count:
            print(f"   📨 Messages confirmed: {confirmed_msg_count} "
                  f"(pending: {len(self._pending_msgs)})")

        self.save()
        return block

    def get_chain_info(self):
        """Get chain summary for API."""
        total_supply = sum(self.balances.values())
        # Node-side hashrate estimate: 2^difficulty / median block gap.
        # Self-reported hashrates are nominal and ~6x understated — the
        # estimate from actual block intervals is the honest number.
        # 2026-12-20: median over a wider window (last 145 blocks) instead of
        # mean over 60 — mean over a short window swings wildly when a stall
        # or a fast burst enters the window (site showed 53 vs 405 within an
        # hour). Median is robust to those outliers; window ~1 difficulty epoch.
        try:
            import statistics as _stats
            _bl = self.blocks[-145:]
            _gaps = [b.header.timestamp - a.header.timestamp
                     for a, b in zip(_bl, _bl[1:])]
            _gaps = [g for g in _gaps if g > 0] or [TESTNET_BLOCK_TIME]
            _med_gap = _stats.median(_gaps)
            network_hashrate_est = int((2 ** self.current_difficulty) / max(_med_gap, 1))
        except Exception:
            network_hashrate_est = 0
        return {
            "height": len(self.blocks) - 1,
            "best_hash": self.blocks[-1].header.hash.hex() if self.blocks else None,
            "genesis_hash": self.blocks[0].header.hash.hex() if self.blocks else None,
            # 2026-12-16 (Review 04 P0-2): cumulative chainwork reported so
            # peers select by work, not height. Peer-reported work is a
            # discovery hint only — fork resolution stays local.
            "chainwork": getattr(self.consensus, 'chainwork', 0),
            "difficulty": self.current_difficulty,
            "block_time": TESTNET_BLOCK_TIME,
            "total_supply": total_supply,
            "total_supply_qz": total_supply / 1e8,
            "max_supply": 42_000_000,
            "circulating_pct": round(total_supply / (42_000_000 * 1e8) * 100, 4),
            "miner_count": self._active_miner_count(),
            "miners_total": len(self.known_miners),
            "mempool_size": self.consensus.mempool.size() if hasattr(self, 'consensus') else len(self.mempool),
            "dev_fund_address": self.dev_wallet['address'] if self.dev_wallet else None,
            "dev_fund_balance": self.balances.get(self.dev_wallet['address'], 0) if self.dev_wallet else 0,
            "dev_fund_balance_qz": self.balances.get(self.dev_wallet['address'], 0) / 1e8 if self.dev_wallet else 0,
            "total_hashrate": sum(m.get('hashrate', 0) for m in self._active_miners().values()),
            "network_hashrate_est": network_hashrate_est,
            "hardware_miners": len(self._active_miners()),
            "founder_timelock": timelock_status(),
        }

    def _active_miner_count(self, max_age_s=600) -> int:
        """Miners (simulated or real) that mined a block in the last 10 min."""
        now = time.time()
        return sum(1 for t in self.miner_last_mined.values()
                   if now - t <= max_age_s)

    def _active_miners(self, max_age_s=600):
        """Return miner_stats pruned to only recently-seen miners."""
        now = time.time()
        stats = getattr(self, 'miner_stats', {})
        return {k: v for k, v in stats.items()
                if (now - v.get('last_submit', 0)) <= max_age_s}

    def get_block(self, height: int):
        """Get block data for API."""
        if height < 0 or height >= len(self.blocks):
            return None
        block = self.blocks[height]
        reward = get_block_reward(height)
        # Miner payout address: v2/v3 coinbases pay the winner's wallet
        # directly (output script = the address, ASCII). Legacy v1
        # coinbases pay a sha256(miner_id) script — nothing to show.
        # (Live-seed hotfix 2026-12-15, folded into the repo before the
        # consensus-integrity deploy.)
        _miner_address = None
        if block.transactions and block.transactions[0].outputs:
            try:
                _s = block.transactions[0].outputs[0][1].decode('utf-8')
                if _s and _s[0] in 'QR':
                    _miner_address = _s
            except Exception:
                _miner_address = None
        return {
            "height": height,
            "hash": block.header.hash.hex(),
            "prev_hash": block.header.prev_block_hash.hex(),
            "merkle_root": block.header.merkle_root.hex(),
            "timestamp": block.header.timestamp,
            "time": time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime(block.header.timestamp)),
            "difficulty": block.header.difficulty_target,
            "nonce": block.header.nonce,
            "version": block.header.version,
            "miner_id": block.header.miner_id.hex(),
            "miner_address": _miner_address,
            "tx_count": len(block.transactions),
            "reward_qz": reward / 1e8,
            "size_bytes": len(block.serialize()),
            "txs": [
                {
                    "txid": tx.txid.hex(),
                    "type": "coinbase" if i == 0 else "transfer",
                    "outputs": [
                        {"amount_sats": amt, "amount_qz": amt / 1e8}
                        for amt, _ in tx.outputs
                    ],
                    "inputs": [
                        {"prev_hash": ph.hex(), "idx": idx}
                        for ph, idx, _, _ in tx.inputs
                    ] if i > 0 else [],
                }
                for i, tx in enumerate(block.transactions)
            ],
        }

    def get_recent_blocks(self, count=10):
        """Get recent blocks for explorer."""
        blocks = []
        start = max(0, len(self.blocks) - count)
        for i in range(len(self.blocks) - 1, start - 1, -1):
            blocks.append(self.get_block(i))
        return blocks

    def get_address(self, address: str):
        """Get address info with real transaction history (signed deltas).

        Outputs pay to script = ASCII address bytes; inputs carry the spender's
        Ed25519 pubkey (address derived via SHA-256[:20]). Net delta per tx:
          outputs_to_me − inputs_spent_by_me  (positive = received)
        """
        from quartz.crypto import public_key_to_address as _pk2a
        addr_b = address.encode()

        # txid → tx map for resolving spent input amounts (UTXO lookups)
        tx_by_txid = {}
        for block in self.blocks:
            for tx in block.transactions:
                tx_by_txid[tx.txid] = (block, tx)

        txs = []
        for i, block in enumerate(self.blocks):
            ts = block.header.timestamp
            for j, tx in enumerate(block.transactions):
                out_amt = sum(amt for amt, script in tx.outputs if script == addr_b)
                in_amt = 0
                if j > 0:  # coinbase has no real inputs
                    for ph, idx, sig, pub in tx.inputs:
                        if pub and len(pub) == 32:
                            try:
                                if _pk2a(pub) == address:
                                    prev = tx_by_txid.get(ph)
                                    if prev and idx < len(prev[1].outputs):
                                        in_amt += prev[1].outputs[idx][0]
                            except Exception:
                                pass
                if out_amt == 0 and in_amt == 0:
                    continue
                net = out_amt - in_amt
                # Counterparty for wallet UIs (resolved to on-chain names client-side)
                counterparty = None
                if j > 0:  # coinbase has no counterparty (mining reward)
                    if net < 0:
                        # We are the sender: first output not paying us
                        for amt, script in tx.outputs:
                            if script != addr_b:
                                try:
                                    counterparty = script.decode('utf-8')
                                except UnicodeDecodeError:
                                    counterparty = script.hex()
                                break
                    else:
                        # We are the recipient: address of the first real spender
                        for ph, idx, sig, pub in tx.inputs:
                            if pub and len(pub) == 32:
                                try:
                                    counterparty = _pk2a(pub)
                                except Exception:
                                    pass
                                break
                txs.append({
                    "block": i,
                    "txid": tx.txid.hex(),
                    "type": "coinbase" if j == 0 else "transfer",
                    "direction": "in" if net >= 0 else "out",
                    "amount_sats": net,  # signed: negative = sent (incl. fee)
                    "amount_qz": net / 1e8,
                    "timestamp": ts,
                    "time": time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime(ts)),
                    "counterparty": counterparty,
                })
        # Founder-timelock transparency: report covenant-locked funds
        # (unspendable at the current tip) and the nearest unlock height.
        locked_sats, next_unlock = 0, None
        if hasattr(self, 'consensus'):
            tip = len(self.blocks) - 1
            for u in self.consensus.utxo_set.get_utxos_for(addr_b):
                if u.lock_until and u.lock_until > tip + 1:
                    locked_sats += u.amount
                    if next_unlock is None or u.lock_until < next_unlock:
                        next_unlock = u.lock_until

        return {
            "address": address,
            "balance_sats": self.balances.get(address, 0),
            "balance_qz": self.balances.get(address, 0) / 1e8,
            "locked_balance_sats": locked_sats,
            "locked_balance_qz": locked_sats / 1e8,
            "next_unlock_block": next_unlock,
            "tx_count": len(txs),
            "transactions": txs[-20:],  # last 20
        }

    def _ensure_save_writer(self):
        """Start the background persistence writer exactly once."""
        if self._save_writer_started:
            return
        self._save_writer_started = True
        threading.Thread(target=self._save_writer, daemon=True,
                         name='chain-saver').start()

    def _save_writer(self):
        # One writer at a time; clear-before-write so any mutation that
        # happens during a write is picked up by the following cycle.
        while True:
            self._save_dirty.wait()
            self._save_dirty.clear()
            try:
                self._save_sync()
            except Exception as e:
                print(f"⚠️ chain save failed (retries on next save): {e}",
                      flush=True)

    def save(self):
        """Mark chain dirty — background writer persists it (async, fast)."""
        self._ensure_save_writer()
        self._save_dirty.set()

    def flush_save(self):
        """Synchronous final save (SIGTERM/restart path). No-op when clean."""
        if self._save_dirty.is_set():
            self._save_dirty.clear()
            self._save_sync()

    def _save_sync(self):
        """Persist the chain state (the slow part).

        json lane: serialize + atomically write chain.json (unchanged).
        sqlite lane: blocks were already written through inside
        LazyBlockList.append (one WAL commit per accepted block); this
        dumps the small state tables (balances / UTXOs / mempool / meta)
        in one transaction on the same save() cadence chain.json had.
        """
        if self._storage_mode == 'sqlite':
            self._save_sync_sqlite()
            return
        data = {
            "blocks": [
                {
                    "header": {
                        "version": b.header.version,
                        "prev_block_hash": b.header.prev_block_hash.hex(),
                        "merkle_root": b.header.merkle_root.hex(),
                        "timestamp": b.header.timestamp,
                        "difficulty_target": b.header.difficulty_target,
                        "nonce": b.header.nonce,
                        "miner_id": b.header.miner_id.hex(),
                    },
                    "tx_count": len(b.transactions),
                    "txs": [
                        {
                            "version": tx.version,
                            "inputs": [
                                {
                                    "prev_hash": ph.hex(),
                                    "idx": idx,
                                    "sig": sig.hex(),
                                    "pubkey": pub.hex(),
                                }
                                for ph, idx, sig, pub in tx.inputs
                            ],
                            "outputs": [
                                {"amount": amt, "script": script.hex()}
                                for amt, script in tx.outputs
                            ],
                            "locktime": tx.locktime,
                            "data": tx.data.hex(),
                        }
                        for tx in b.transactions
                    ],
                }
                for b in self.blocks
            ],
            "balances": self.balances,
            "known_miners": [m.hex() for m in self.known_miners],
            "current_difficulty": self.current_difficulty,
            "synthetic_utxos": getattr(self, 'synthetic_utxos', []),
            "pending_msgs": getattr(self, '_pending_msgs', []),
            "mempool": [
                {
                    "version": tx.version,
                    "inputs": [
                        {
                            "prev_hash": ph.hex(),
                            "idx": idx,
                            "sig": sig.hex(),
                            "pubkey": pub.hex(),
                        }
                        for ph, idx, sig, pub in tx.inputs
                    ],
                    "outputs": [
                        {"amount": amt, "script": script.hex()}
                        for amt, script in tx.outputs
                    ],
                    "locktime": tx.locktime,
                    "data": tx.data.hex(),
                }
                for tx in self.mempool
            ],
        }
        with self._save_lock:
            tmp = CHAIN_FILE + '.tmp'
            with open(tmp, 'w') as f:
                json.dump(data, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, CHAIN_FILE)  # atomic: readers never see a partial file

    def _save_sync_sqlite(self):
        """sqlite lane state dump (blocks ride LazyBlockList.append)."""
        utxo_set = None
        if hasattr(self, 'consensus'):
            utxo_set = getattr(self.consensus, 'utxo_set', None)
        _mlm = {_miner_key_out(k): v
                for k, v in getattr(self, 'miner_last_mined', {}).items()}
        with self._save_lock:
            self._store.dump_state(
                balances=self.balances,
                known_miners=[m.hex() for m in self.known_miners],
                current_difficulty=self.current_difficulty,
                synthetic_utxos=getattr(self, 'synthetic_utxos', []),
                pending_msgs=getattr(self, '_pending_msgs', []),
                mempool=self.mempool,
                utxo_set=utxo_set,
                miner_last_mined=_mlm,
                node_registry=getattr(self, 'node_registry', None),
                miner_stats=getattr(self, 'miner_stats', {}),
                # 2026-12-15 (Review 03 §04 P0-2): balances-dump anchor —
                # lets the next boot replay exactly the span this dump
                # misses (crash between a block append and this dump).
                chain_height=len(self.blocks) - 1,
            )

    def save_pending_msgs(self):
        """Persist pending messages only (small, fast — safe to call per POST).

        chain.json is 20+ MB and is written on block acceptance by the
        mining thread; writing it per message post would hammer the disk
        and race the mining thread. This delta file is the durable record
        for messages.
        """
        tmp = PENDING_MSGS_FILE + '.tmp'
        with open(tmp, 'w') as f:
            json.dump({"pending_msgs": getattr(self, '_pending_msgs', [])}, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, PENDING_MSGS_FILE)

    def apply_peer_blocks(self, disk_blocks: list, state: dict = None):
        """Apply blocks fetched from a peer (incremental p2p sync).

        Each block must extend our tip (prev-hash linked) and pass full
        consensus validation (consensus.accept_block — same path the miner
        uses). On success the legacy balances dict is REPLACED by the peer's
        authoritative copy when provided (wallet payout attribution lives
        in the producing node's balances, not in block data — known
        limitation of the coinbase format).
        Returns (applied_count, error_or_None).
        """
        applied = 0
        for bd in disk_blocks:
            block = _block_from_disk_dict(bd)
            if block.header.prev_block_hash != self.blocks[-1].header.hash:
                return applied, (f"prev-hash mismatch at height {len(self.blocks)} "
                                 f"(peer block does not extend our tip)")
            ok, reason = self.consensus.accept_block(block)
            if not ok:
                return applied, f"consensus rejected block at height {len(self.blocks)}: {reason}"
            # accept_block appended to consensus.blocks and updated UTXO/
            # balances/mempool/difficulty — mirror into legacy view
            self.blocks = self.consensus.blocks
            self.balances = self.consensus.balances
            self.mempool = [t for t in self.mempool
                            if t.txid not in {x.txid for x in block.transactions}]
            # coinbase_wins: chain-truth win counts — incremented for ANY
            # applied block, local or synced-from-peer (the payout address
            # is in the coinbase, on-chain verifiable). Keeps blocks_found
            # on standby/gateway nodes current between restarts without
            # touching transport-derived miner_stats (2026-12-13).
            try:
                _txs = getattr(block, 'transactions', None) or []
                if _txs and getattr(_txs[0], 'outputs', None):
                    _script = _txs[0].outputs[0][1]
                    _addr = (_script.decode('utf-8', 'replace')
                             if isinstance(_script, bytes) else str(_script))
                    if _addr:
                        if not hasattr(self, 'coinbase_wins'):
                            self.coinbase_wins = {}
                        _wk = _addr.encode()[:6].hex()
                        _w = self.coinbase_wins.setdefault(_wk, {
                            'address': _addr, 'hashrate': 0, 'blocks_found': 0,
                            'first_seen': block.header.timestamp,
                            'last_submit': block.header.timestamp})
                        _w['blocks_found'] += 1
                        _w['last_submit'] = max(_w.get('last_submit', 0),
                                                block.header.timestamp)
            except Exception:
                pass
            applied += 1
        if state:
            if 'balances' in state:
                self.balances = dict(state['balances'])
            if 'known_miners' in state:
                self.known_miners |= set(bytes.fromhex(m) for m in state['known_miners'])
            if 'current_difficulty' in state:
                self.current_difficulty = state['current_difficulty']
            if 'synthetic_utxos' in state:
                self.synthetic_utxos = state['synthetic_utxos']
        if applied:
            self.save()
        return applied, None

    def _rebuild_coinbase_wins(self):
        """Rebuild lifetime win counts from the chain (2026-12-12):
        blocks_found counts ADOPTED blocks per payout address (coinbase
        output[0]) — a scan at load, so restarts no longer reset the
        graph's block counts to share-counts-since-boot.
        (2026-12-13 FIX: this used to write into miner_stats itself — on
        standby/gateway nodes that sync foreign blocks, every coinbase
        address in the synced chain became a fake "active miner" with
        last_submit = block timestamp, so the beacon claimed the whole
        fleet. Win history now lives in coinbase_wins (chain truth,
        joined into miners/active for blocks_found); miner_stats stays
        strictly transport-derived: who actually polls/submits THIS node.)
        Shared by the json and sqlite load paths — in sqlite mode the
        scan streams from the DB via LazyBlockList.__iter__.
        """
        self.coinbase_wins = {}
        for _bi, _b in enumerate(self.blocks):
            if _bi == 0:
                continue  # genesis allocation, not a mined win
            _txs = getattr(_b, 'transactions', None) or []
            if not _txs or not getattr(_txs[0], 'outputs', None):
                continue
            _script = _txs[0].outputs[0][1]
            _addr = _script.decode('utf-8', 'replace') if isinstance(_script, bytes) else str(_script)
            if not _addr:
                continue
            _k = _addr.encode()[:6].hex()
            _ts = _b.header.timestamp
            _st = self.coinbase_wins.setdefault(_k, {
                'address': _addr, 'hashrate': 0, 'blocks_found': 0,
                'first_seen': _ts, 'last_submit': _ts})
            _st['blocks_found'] += 1
            _st['last_submit'] = max(_st.get('last_submit', 0), _ts)

    def load(self):
        """Load chain from disk."""
        if self._storage_mode == 'sqlite':
            self._load_sqlite()
            return
        with open(CHAIN_FILE) as f:
            data = json.load(f)

        for bd in data['blocks']:
            self.blocks.append(_block_from_disk_dict(bd))

        # 2026-12-15 (Review 03 §04 P0-2): verify contiguous parent links
        # before serving work — refuse to start on a broken chain.
        _broken = [i for i in range(1, len(self.blocks))
                   if self.blocks[i].header.prev_block_hash
                   != self.blocks[i - 1].header.hash]
        if _broken:
            raise SystemExit(
                f"chain.json parent-link verification FAILED at "
                f"{len(_broken)} position(s) (first: {_broken[:5]}) — "
                f"refusing to serve work")

        self.balances = data.get('balances', {})
        self.known_miners = set(bytes.fromhex(m) for m in data.get('known_miners', []))
        # Rebuild lifetime win counts from the chain — see
        # _rebuild_coinbase_wins() (shared with the sqlite load path).
        try:
            self._rebuild_coinbase_wins()
        except Exception as _e:
            print(f"⚠️ coinbase_wins rebuild skipped: {_e}")
        # Deadlock guard (2026-12-09 freeze): /mining/work serves
        # target_bits == consensus difficulty, so when difficulty outruns the
        # fleet's hashpower, no board can ever submit again — and the per-block
        # retarget can't descend without blocks. The stored value is also
        # STALE whenever the hash algorithm or fleet changes (the P1 cutover
        # descended it to 11 on templates-era gap distortion) — force the
        # fleet-reachable level at load; the retarget manages it from there.
        # 2026-12-11: standby nodes (QUARTZ_PEERS set) RESTORE the stored
        # value instead — it is the difficulty the chain was actually mined
        # at, and forcing the floor here made incremental sync reject every
        # block whenever the live estimator legitimately sat below the floor
        # (the 12-drift window). A genuinely stale file still degrades to
        # the snapshot resync; the retarget manages the restored value.
        # 2026-12-15 (Review 03 §05): boot difficulty is CHAIN-DERIVED —
        # recomputed from block headers alone (the value the runtime would
        # hold after accepting the tip). Replaces the boot-clamp force-13 /
        # QUARTZ_PEERS boot-restore local-state policies, which an
        # independent replayer could not reproduce. The freeze guard
        # remains the stall backstop.
        _stored_diff = data.get('current_difficulty')
        if len(self.blocks) > 0:
            self.current_difficulty = derive_chain_difficulty(
                self.blocks, RETARGET_PERIOD, TESTNET_BLOCK_TIME,
                default_bits=TESTNET_DIFFICULTY)
            _log_adj({'source': 'boot-chain-derived',
                      'height': len(self.blocks) - 1,
                      'stored_bits': _stored_diff,
                      'bits': self.current_difficulty})
        else:
            self.current_difficulty = TESTNET_DIFFICULTY
        self.synthetic_utxos = data.get('synthetic_utxos', [])
        # Restore pending (unconfirmed) messages — incl. name registry entries.
        # pending_msgs.json is authoritative (written on every message POST);
        # chain.json's copy is a fallback for saves made before that file existed.
        if os.path.exists(PENDING_MSGS_FILE):
            try:
                with open(PENDING_MSGS_FILE) as f:
                    self._pending_msgs = json.load(f).get('pending_msgs', [])
            except (json.JSONDecodeError, OSError):
                self._pending_msgs = data.get('pending_msgs', [])
        else:
            self._pending_msgs = data.get('pending_msgs', [])

        # Restore mempool
        self.mempool = []
        for td in data.get('mempool', []):
            inputs = [
                (
                    bytes.fromhex(ti['prev_hash']),
                    ti['idx'],
                    bytes.fromhex(ti['sig']),
                    bytes.fromhex(ti['pubkey']),
                )
                for ti in td.get('inputs', [])
            ]
            outputs = [
                (to['amount'], bytes.fromhex(to['script']))
                for to in td.get('outputs', [])
            ]
            self.mempool.append(Transaction(
                version=td.get('version', 1),
                inputs=inputs,
                outputs=outputs,
                locktime=td.get('locktime', 0),
                data=bytes.fromhex(td.get('data', '')),
            ))

        print(f"📦 Loaded {len(self.blocks)} blocks from disk (difficulty: {self.current_difficulty}, mempool: {len(self.mempool)} txs)")

    def _load_sqlite(self):
        """Restore state from chain.db (sqlite storage lane).

        Blocks are NOT materialized — LazyBlockList serves them from the
        DB on demand (that is the RSS win); the full-chain coinbase_wins
        scan below streams through LazyBlockList.__iter__. State semantics
        mirror the json lane exactly: pending_msgs.json stays
        authoritative for messages, the boot-clamp/boot-restore difficulty
        policy is identical.
        """
        # 2026-12-15 (Review 03 §04 P0-2): verify contiguous parent links
        # before serving work — refuse to start on a broken chain.
        _breaches = self._store.verify_chain_integrity()
        if _breaches:
            for _b in _breaches[:10]:
                print(f"🚨 CHAIN INTEGRITY BREACH: {_b}", flush=True)
            raise SystemExit(
                f"chain.db parent-link verification FAILED "
                f"({len(_breaches)} breach(es)) — refusing to serve work")

        st = self._store.load_state()

        self.balances = st['balances']
        # 2026-12-15 (Review 03 §04 P0-2): balances-dump anchor — the tip
        # height this state dump corresponds to; the post-init reconcile
        # replays exactly the span the dump missed (crash window).
        self._balances_replay_from = st.get('balances_height')
        self.known_miners = set(bytes.fromhex(m) for m in st['known_miners'])
        try:
            self._rebuild_coinbase_wins()
        except Exception as _e:
            print(f"⚠️ coinbase_wins rebuild skipped: {_e}")
        # Same difficulty policy as the json lane — 2026-12-15 (Review 03
        # §05): CHAIN-DERIVED, replacing the boot-clamp force-13 /
        # QUARTZ_PEERS boot-restore local-state policies.
        _stored_diff = st.get('current_difficulty')
        if len(self.blocks) > 0:
            self.current_difficulty = derive_chain_difficulty(
                self.blocks, RETARGET_PERIOD, TESTNET_BLOCK_TIME,
                default_bits=TESTNET_DIFFICULTY)
            _log_adj({'source': 'boot-chain-derived',
                      'height': len(self.blocks) - 1,
                      'stored_bits': _stored_diff,
                      'bits': self.current_difficulty})
        else:
            self.current_difficulty = TESTNET_DIFFICULTY
        self.synthetic_utxos = st.get('synthetic_utxos', [])
        # pending_msgs.json is authoritative (written on every message POST);
        # the DB's meta copy is the fallback (chain.json's role in the json lane).
        if os.path.exists(PENDING_MSGS_FILE):
            try:
                with open(PENDING_MSGS_FILE) as f:
                    self._pending_msgs = json.load(f).get('pending_msgs', [])
            except (json.JSONDecodeError, OSError):
                self._pending_msgs = st.get('pending_msgs', [])
        else:
            self._pending_msgs = st.get('pending_msgs', [])

        # Restore mempool (legacy view; synced into consensus.mempool post-init)
        self.mempool = []
        for td in st.get('mempool_txs', []):
            self.mempool.append(tx_from_disk_dict(td))

        # sqlite-only durability extras (json lane resets these at boot):
        # miner_last_mined keys may be bytes (miner_id) — stored hex-safe.
        self.miner_last_mined = {
            _miner_key_in(k): v
            for k, v in (st.get('miner_last_mined') or {}).items()}
        if st.get('node_registry') is not None and not os.path.exists(NODES_FILE):
            self.node_registry = st['node_registry']
        # 2026-12-13: the miner registry persists across restarts — the
        # boards that polled this node historically reappear with their
        # real ages (the graph's gray/stale state) instead of vanishing
        # until their next poll. Transport-derived entries ONLY (the
        # chain-absorbed fakes stay out — that was the topology bug).
        # blocks_found resets here: the coinbase_wins rebuild below carries
        # the full lifetime from the chain scan — summing both would
        # double-count the pre-boot wins.
        self.miner_stats = {}
        for _mk, _mv in (st.get('miner_stats') or {}).items():
            _mv['blocks_found'] = 0
            self.miner_stats[_mk] = _mv

        print(f"📦 Loaded {len(self.blocks)} blocks from disk "
              f"(difficulty: {self.current_difficulty}, "
              f"mempool: {len(self.mempool)} txs) [sqlite: {self._db_path}]")


# Genesis pre-allocation for faucet
INITIAL_GENESIS_REWARD = 50 * 10**8  # 50 QZ


def _p1_verify_share(chain, job_id, nonce, header_hex, miner_addr):
    """P1 stage 1 — verify-only share checking (2026-12-11).

    ASYNC: the submit handler only ENQUEUES the share here (microseconds);
    a background verifier thread does the actual checking. Running the
    verification-mode CrystalHash inline cost ~1s of GIL-heavy Python per
    share and stalled the API during submission bursts (observed live
    2026-12-11 ~11:07 — concurrent polls/curls starved mid-wave).

    Purely observational — the caller still builds blocks server-side.
    Checks per share: see _p1_verify_one.
    """
    stats = getattr(chain, '_verify_stats', None)
    if stats is None:
        stats = chain._verify_stats = {
            'mode': 'P1-stage1-verify-only',
            'started_at': time.time(),
            'shares': 0, 'structural_pass': 0, 'unknown_job': 0,
            'header_mismatch': 0, 'pow_pass': 0, 'pow_fail': 0,
            'verify_errors': 0, 'queue_dropped': 0,
            'relay_submits': 0,  # 2026-12-13: mesh-relay submissions matched by content
        }

    q = getattr(chain, '_verify_queue', None)
    if q is None:
        import queue as _q
        q = chain._verify_queue = _q.Queue(maxsize=500)

    t = getattr(chain, '_verify_thread', None)
    if t is None or not t.is_alive():
        import threading as _th
        t = _th.Thread(target=_p1_verify_worker, args=(chain,),
                       daemon=True, name='p1-verify')
        chain._verify_thread = t
        t.start()

    try:
        q.put_nowait((job_id, nonce, header_hex, miner_addr))
    except Exception:
        # queue full — drop the oldest pending share, take this one
        stats['queue_dropped'] += 1
        try:
            q.get_nowait()
        except Exception:
            pass
        try:
            q.put_nowait((job_id, nonce, header_hex, miner_addr))
        except Exception:
            stats['queue_dropped'] += 1


def _p1_verify_worker(chain):
    """Background verifier loop for P1 stage 1 (daemon)."""
    import queue as _q
    q = chain._verify_queue
    while True:
        try:
            job_id, nonce, header_hex, miner_addr = q.get(timeout=30)
        except _q.Empty:
            continue
        try:
            _p1_verify_one(chain, job_id, nonce, header_hex, miner_addr)
        except Exception:
            stats = chain._verify_stats
            stats['verify_errors'] = stats.get('verify_errors', 0) + 1


def _p1_verify_one(chain, job_id, nonce, header_hex, miner_addr):
    """One share's verification checks + stats (runs on the verifier thread).

      1. Structural — did the board hash the header we actually served
         for this job_id? (anti-fabrication baseline)
      2. PoW (verification mode) — recompute CrystalHash v2 without the
         eFuse key and check the target. The hardware-gated hash can't
         be reproduced server-side (that trust anchor is P2's attestation
         layer), so the pass rate measures cross-implementation alignment:
         boards whose hash path matches the node's verification mode pass;
         HMAC-active boards won't.
    """
    stats = chain._verify_stats
    stats['shares'] += 1

    addr_key = (miner_addr or '?')[:16]
    per = stats.setdefault('by_addr', {}).setdefault(
        addr_key, {'shares': 0, 'structural_pass': 0, 'pow_pass': 0})
    per['shares'] += 1

    jobs = getattr(chain, '_served_jobs', None) or {}
    job = jobs.get(job_id)
    header_bytes = bytes.fromhex(header_hex) if header_hex else b''

    if job is None:
        stats['unknown_job'] += 1
    elif header_bytes[:76] == job['header_bytes'][:76]:
        stats['structural_pass'] += 1
        per['structural_pass'] += 1
    else:
        stats['header_mismatch'] += 1

    if len(header_bytes) == 80 and job is not None:
        try:
            from quartz.crystal_hash import (crystal_hash_firmware,
                                             check_difficulty, SCRATCHPAD_SIZE,
                                             BLANK_DEVICE_KEY)
            n = int(nonce)
            # Firmware-exact hash — try all fleet variants: scratchpad sizes
            # (16KB LITE latest classic build / 32KB older classic builds /
            # 256KB PSRAM boards) × HMAC modes (software fallback = classic
            # boards; no-injection = S3 boards whose esp_hmac call failed on
            # an unprovisioned eFuse key) + the blank-key form (2026-12-31: a
            # board with no eFuse key at all). S3 boards WITH a provisioned
            # key diverge — that trust gap is P2's attestation layer.
            size_hit = None
            variant_hit = None
            for sz in (16384, 32768, SCRATCHPAD_SIZE):
                for fb in (True, False):
                    vh = crystal_hash_firmware(header_bytes, n, scratchpad_size=sz,
                                               software_hmac_fallback=fb)
                    if check_difficulty(vh, job['target_bits']):
                        size_hit = sz
                        variant_hit = ('swfb' if fb else 'nohmac') + '_' + str(sz // 1024) + 'k'
                        break
                if size_hit is None:
                    # 2026-12-31: the blank-key form — same variant
                    # consensus.validate_block accepts.
                    vh = crystal_hash_firmware(header_bytes, n, scratchpad_size=sz,
                                               software_hmac_fallback=True,
                                               device_key=BLANK_DEVICE_KEY)
                    if check_difficulty(vh, job['target_bits']):
                        size_hit = sz
                        variant_hit = 'zerokey_' + str(sz // 1024) + 'k'
                if size_hit is not None:
                    break
            if size_hit is not None:
                stats['pow_pass'] += 1
                per['pow_pass'] += 1
                per['hash_variant'] = variant_hit
                _v_key = 'pow_pass_' + variant_hit
                stats[_v_key] = stats.get(_v_key, 0) + 1
            else:
                stats['pow_fail'] += 1
        except Exception:
            stats['verify_errors'] += 1

    if stats['shares'] % 100 == 0:
        sp = stats['pow_pass']
        print(f"🔍 P1-verify: {stats['shares']} shares | structural "
              f"{stats['structural_pass']} | pow(verify-mode) {sp} | "
              f"unknown_job {stats['unknown_job']} | mismatches "
              f"{stats['header_mismatch']} | errors {stats['verify_errors']}")


# === 2026-12-14: registered-miners allowlist (emulator-problem fix) ===
# Blocks from addresses not on this list are rejected at /mining/submit.
# Managed by the hardware track (Norman + Jaroslav); hot-reloads on mtime.
ALLOWED_MINERS_PATH = '/srv/quartz-node/allowed_miners.json'
_allowed_cache = {'mtime': None, 'set': frozenset()}


def _load_allowed_miners():
    try:
        mtime = os.path.getmtime(ALLOWED_MINERS_PATH)
    except OSError:
        return frozenset()
    if _allowed_cache['mtime'] == mtime:
        return _allowed_cache['set']
    try:
        with open(ALLOWED_MINERS_PATH) as f:
            data = json.load(f)
        addrs = frozenset(a for a in (data if isinstance(data, list)
                                      else data.get('addresses', []))
                          if isinstance(a, str) and a)
    except Exception as e:
        print("⛏ allowlist load failed (%s) — keeping previous list" % e, flush=True)
        return _allowed_cache['set']
    _allowed_cache['mtime'] = mtime
    _allowed_cache['set'] = addrs
    return addrs


# === 2026-12-29: coordinator list (Norman's decision — phase 1) ===
# A coordinator hands in OTHER boards' finds: it is the submitter, the
# matched template's coinbase pays the finder. A coordinator-only wallet may
# not mine — ANY find whose template pays a coordinator-only wallet is
# refused at /mining/submit, whoever hands it in (2026-12-30: checking only
# the submitter left the relay path open — a neighbour relayed a
# coordinator's FOUND frames and the coordinator was paid for 25 blocks).
# /mining/register refuses coordinator wallets. No API writes this file yet:
# who may become a coordinator is an open rule question, so it is managed by
# hand like the miner list. Hot-reloads on mtime.
COORDINATORS_PATH = os.environ.get('QUARTZ_COORDINATORS_FILE',
                                   '/srv/quartz-node/coordinators.json')
_coordinators_cache = {'mtime': None, 'set': frozenset()}


def _load_coordinators():
    try:
        mtime = os.path.getmtime(COORDINATORS_PATH)
    except OSError:
        return frozenset()
    if _coordinators_cache['mtime'] == mtime:
        return _coordinators_cache['set']
    try:
        with open(COORDINATORS_PATH) as f:
            data = json.load(f)
        addrs = frozenset(a for a in (data if isinstance(data, list)
                                      else data.get('addresses', []))
                          if isinstance(a, str) and a)
    except Exception as e:
        print("⛏ coordinator list load failed (%s) — keeping previous list" % e, flush=True)
        return _coordinators_cache['set']
    _coordinators_cache['mtime'] = mtime
    _coordinators_cache['set'] = addrs
    return addrs


def _coordinator_find(template_addr, miners, coordinators):
    """True when the matched template pays a coordinator-only wallet: the
    block's coinbase would credit a coordinator, and coordinators do not
    mine — no matter who hands the find in (the coordinator itself, or a
    neighbour relaying its FOUND frame). An address that is also on the
    miner list is a miner and may."""
    return (bool(template_addr) and template_addr in coordinators
            and template_addr not in miners)


# === 2026-12-14 v2: registered mining keys (keyed-gate verification) ===
# address → mining key (hex). Managed by the hardware track; hot-reloads.
# v090.2: env-overridable — standby nodes (Pi bundle) ship their own copy at
# $DEST/miner_keys.json and point QUARTZ_MINER_KEYS_FILE at it. The seed and
# the refnode use the default (both live on this box).
MINER_KEYS_PATH = os.environ.get('QUARTZ_MINER_KEYS_FILE',
                                 '/srv/quartz-node/miner_keys.json')
_miner_keys_cache = {'mtime': None, 'map': {}}


def _load_miner_keys():
    try:
        mtime = os.path.getmtime(MINER_KEYS_PATH)
    except OSError:
        return {}
    if _miner_keys_cache['mtime'] == mtime:
        return _miner_keys_cache['map']
    try:
        with open(MINER_KEYS_PATH) as f:
            data = json.load(f)
        km = {k: v for k, v in (data if isinstance(data, dict) else {}).items()
              if isinstance(k, str) and isinstance(v, str) and k and v}
    except Exception as e:
        print("⛏ miner-keys load failed (%s) — keeping previous map" % e, flush=True)
        return _miner_keys_cache['map']
    _miner_keys_cache['mtime'] = mtime
    _miner_keys_cache['map'] = km
    set_device_keys(km)  # v090.2: push into the consensus PoW matrix
    return km


# 2026-12-27: registration is a read-modify-write of two files that every
# mining submit reads. The writes are serialised (ThreadingHTTPServer used
# to let two registrations interleave) and each file is replaced whole.
_MINER_REG_LOCK = threading.Lock()


def _write_json_private(path, obj):
    """Replace `path` with `obj` as JSON — atomically and privately.

    Written to a temporary file in the SAME directory (so the final rename
    never crosses filesystems), flushed, then renamed over the target:
    a crash or a concurrent reader never sees a truncated file. The result
    is mode 0600 whether the file is new or already existed."""
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or '.',
                               prefix=os.path.basename(path) + '.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(obj, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    os.chmod(path, 0o600)


# === The throttle (Norman's design): per-identity accepted-submission caps ===
# Each address submits at most RATE_LIMIT_PER_HOUR accepted blocks per rolling
# hour — board-plausible rates. A CPU fleet gets clamped to the same ceiling.
RATE_LIMIT_PER_HOUR = 30
RATE_WINDOW_S = 3600
_rate_limits = {}


class QuartzAPIHandler(BaseHTTPRequestHandler):
    """HTTP API for block explorer and wallets."""

    chain = None  # set by main()
    relay_url = None  # set by main() when QUARTZ_RELAY_URL is configured

    # Gateway mode: consensus/mutating endpoints are forwarded to the
    # upstream node verbatim. Block building happens at the upstream tip
    # (share-triggered mining), so relaying cannot orphan a miner's work.
    # Read/explorer endpoints keep being served from the local synced chain.
    # NOTE: mining/work + mining/submit are handled hybrid (relay-first,
    # local fallback) inside their handlers — see _try_forward.
    # (2026-12-13 FIX: '/api/v1/mine' used to ride this PREFIX list, and
    # startswith('/api/v1/mine') also swallowed /api/v1/mining/* and
    # /api/v1/miners/* — gateways blind-forwarded work polls AND submits
    # (the hybrid local-fallback handlers below were dead code), and
    # /api/v1/miners/active served the UPSTREAM's fleet list verbatim,
    # which the node beacon then claimed as its own miners. That mis-drew
    # the whole network graph: every board looked connected to every
    # gateway. '/api/v1/mine' is exact-match only now.)
    RELAY_PREFIXES = (
        '/api/v1/messages/send',  # POST — pending-message state
        '/api/v1/faucet',         # POST — creates a transaction
        '/api/v1/send',           # POST — creates a transaction
        '/api/v1/agent/decide',   # POST — LLM demo
        '/api/v1/inference/',     # all inference endpoints
    )
    RELAY_EXACT = (
        '/api/v1/mine',           # POST — demo block trigger (exact only)
    )

    def _should_relay(self, path):
        return (self.relay_url
                and (path in self.RELAY_EXACT
                     or any(path == p or path.startswith(p)
                            for p in self.RELAY_PREFIXES)))

    def _do_forward(self, method, data=None):
        """Forward this request to the upstream node, stream its answer
        back verbatim. Returns True if a response was delivered to the
        client (including upstream HTTP errors), False ONLY on
        connection-level failure (nothing written — caller may fall back)."""
        import urllib.request, urllib.error, gzip as _gzip
        url = self.relay_url + self.path  # raw path: keeps query string
        req = urllib.request.Request(
            url, data=data, method=method,
            headers={'Accept-Encoding': 'gzip',
                     'Content-Type': 'application/json',
                     'User-Agent': 'QuartzNode/1.0 (+https://quartzchain.net)'})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read()
                if r.headers.get('Content-Encoding', '').lower() == 'gzip':
                    raw = _gzip.decompress(raw)
                self.send_response(r.status)
                self.send_header('Content-Type',
                                 r.headers.get('Content-Type', 'application/json'))
                self.send_header('Access-Control-Allow-Origin', '*')
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return True
        except urllib.error.HTTPError as e:
            raw = e.read()
            self.send_response(e.code)
            self.send_header('Content-Type',
                             e.headers.get('Content-Type', 'application/json'))
            self.send_header('Access-Control-Allow-Origin', '*')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return True
        except Exception as e:
            print(f"⚠️ upstream {self.relay_url} unreachable "
                  f"({type(e).__name__})", flush=True)
            return False

    def _relay_request(self, method):
        """Blind relay (no local fallback): forward upstream, answer 502
        with a clear message if the upstream is unreachable."""
        data = None
        if method == 'POST':
            n = int(self.headers.get('Content-Length', 0) or 0)
            if n:
                data = self.rfile.read(n)
        if not self._do_forward(method, data):
            self.json_error(502, f"upstream node unreachable "
                                 f"— local chain serving continues")

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip('/') or '/'

        if self._should_relay(path):
            self._relay_request('GET')
            return

        if path == '/' or path == '/api':
            self.json_response({"name": "Quartz Testnet", "version": "0.1.0", "status": "running"})

        if path == '/api/v1/auth/challenge':
            # Login-with-Quartz step 1: issue a single-use signing challenge.
            # The client signs it with their wallet key; /auth/verify checks
            # the signature AND that the nonce is fresh and unused.
            qs = parse_qs(parsed.query)
            origin = qs.get('origin', [''])[0][:100]
            nonce = os.urandom(16).hex()
            if not hasattr(self.chain, '_auth_challenges'):
                self.chain._auth_challenges = {}
            # opportunistic cleanup (>10 min old)
            now = time.time()
            for c, ts in list(self.chain._auth_challenges.items()):
                if now - ts > 600:
                    del self.chain._auth_challenges[c]
            challenge = f"quartz-login:{origin}:{nonce}"
            # store the FULL challenge string — verify matches exactly, so a
            # tampered origin/domain can't ride a stolen nonce
            self.chain._auth_challenges[challenge] = now
            self.json_response({"challenge": challenge,
                                "nonce": nonce,
                                "expires_in": 300})

        elif path == '/api/v1/info':
            self.json_response(self.chain.get_chain_info())

        elif path == '/api/v1/params':
            # VD-3: the effective rulebook. An independent verifier
            # recomputes params_hash from this payload and compares it
            # against the release notes — no source archaeology needed.
            self.json_response({
                'network': NETWORK,
                'params_hash': PARAMS_HASH,
                'divergences': ENV_DIVERGENCES,
                'params': effective_params(NETWORK),
            })

        elif path == '/api/v1/snapshot':
            # Full chain file for standby nodes (always current — read from
            # the live chain's persistence path, no copy/cron needed).
            # sqlite lane: export from chain.db in the SAME JSON shape
            # (same key order as the chain.json writer) — the Pi must not
            # notice the switch.
            try:
                if getattr(self.chain, '_storage_mode', 'json') == 'sqlite':
                    data = json.dumps(self.chain._store.export_snapshot(),
                                      indent=2).encode()
                else:
                    with open(CHAIN_FILE, 'rb') as f:
                        data = f.read()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except OSError:
                self.json_error(500, "Snapshot unavailable")

        elif path == '/api/v1/nodes':
            # Public node registry for the network graph — self-reported,
            # anonymous (node_id only; no IPs stored or served).
            _reg = getattr(self.chain, 'node_registry', None)
            if _reg is None:
                _reg = _load_node_registry()
            _now = time.time()
            _nodes = []
            for _nid, _e in _reg.items():
                _nodes.append({
                    'node_id': _nid,
                    'role': _e.get('role'),
                    'height': _e.get('height'),
                    'miners': _e.get('miners', []),
                    'edges': [{'relayer': _ee.get('relayer', '')[:10],
                               'finder': _ee.get('finder', '')[:10]}
                              for _ee in _e.get('edges', [])],
                    'last_seen_ago_s': max(0, int(_now - _e.get('last_seen', 0))),
                })
            _nodes.sort(key=lambda n: n['last_seen_ago_s'])
            # 2026-12-13: the serving node's OWN observed mesh edges ride
            # along as mesh_edges — the seed doesn't beacon itself, so its
            # fleet-wide relay view would otherwise never reach the graph.
            _own_edges = []
            _re = getattr(self.chain, 'relay_edges', {})
            _nowe = time.time()
            for _e in _re.values():
                if _nowe - _e['last_ts'] > _MESH_EDGE_TTL_S:
                    continue
                _own_edges.append({'relayer': _e['relayer'][:10],
                                   'finder': _e['finder'][:10]})
            self.json_response({'nodes': _nodes,
                                'mesh_edges': _own_edges,
                                'chain_height': len(self.chain.blocks) - 1})

        elif path == '/api/v1/nodes/adjustments':
            # Controller decision log (Review 02 rollout step 1). Sources:
            # retarget | freeze-guard | boot-clamp | boot-restore | shadow
            # (§03B candidate — observation only, never consensus).
            # Accepted/rejected totals live at /api/v1/mining/verify-stats.
            self.json_response({'events': list(ADJ_EVENTS),
                                'chain_height': len(self.chain.blocks) - 1})

        elif path == '/api/v1/nodes/register':
            # GET variant of the beacon register (2026-12-11): Cloudflare
            # blocks POSTs from some egress IPs at the edge (observed: the
            # Pi's tunnel egress got 403 on POST while its GETs pass all
            # day), so beacons can also register via query params. Same
            # validation + per-IP rate limit as the POST form.
            qs = parse_qs(parsed.query)
            _nid = str(qs.get('node_id', [''])[0])[:32]
            _role = str(qs.get('role', ['standby'])[0])[:16]
            try:
                _h = max(0, min(10**9, int(qs.get('height', ['0'])[0])))
            except Exception:
                _h = 0
            _miners_raw = str(qs.get('miners', [''])[0])[:2000]
            _miners = []
            for _pair in _miners_raw.split(','):
                if ':' in _pair:
                    _a, _r = _pair.split(':', 1)
                    if _a:
                        _miners.append({'addr': _a, 'hashrate': _r})
            # 2026-12-13: observed ESP-NOW mesh relay edges —
            # 'relayer:finder' truncated-address pairs (beacon.py caps at 40).
            _edges_raw = str(qs.get('edges', [''])[0])[:2400]
            _edges = []
            for _pair in _edges_raw.split(','):
                if ':' in _pair:
                    _a, _f = _pair.split(':', 1)
                    if _a and _f:
                        _edges.append({'relayer': _a, 'finder': _f})
            _hexok = len(_nid) >= 8 and all(c in '0123456789abcdef' for c in _nid)
            if not _hexok or _role not in ('gateway', 'standby', 'seed'):
                self.json_error(400, 'node_id must be 8-32 hex chars; role gateway|standby|seed')
                return
            if not hasattr(self.chain, 'node_registry'):
                self.chain.node_registry = _load_node_registry()
            _reg = self.chain.node_registry
            _now = time.time()
            _rate = getattr(self.chain, '_node_reg_rate', None)
            if _rate is None:
                _rate = self.chain._node_reg_rate = {}
            if len(_rate) > 10000:
                _rate.clear()
            # Rate-limit key: real client IP when proxied (nginx sends
            # X-Real-IP) — without this every CF-proxied beat shares one
            # 127.0.0.1 bucket and collides with other gateways.
            # (Live-seed hotfix 2026-12-15, folded into the repo.)
            # v2026-12-27: _client_ip prefers CF-Connecting-IP — X-Real-IP is
            # the Cloudflare edge, so many visitors still shared a bucket.
            _client = _client_ip(self)
            if _now - _rate.get(_client, 0) < 20:
                self.json_error(429, 'slow down')
                return
            _rate[_client] = _now
            _entry = _reg.get(_nid, {'first_seen': _now})
            _entry.update({'role': _role, 'height': _h, 'last_seen': _now,
                           'miners': _miners, 'edges': _edges})
            _reg[_nid] = _entry
            for _k in [k for k, v in _reg.items() if _now - v.get('last_seen', 0) > 3600]:
                _reg.pop(_k)
            _save_node_registry(_reg)
            self.json_response({'ok': True, 'nodes': len(_reg)})

        elif path == '/api/v1/blocks/recent':
            self.json_response(self.chain.get_recent_blocks(20))

        elif path.startswith('/api/v1/blocks/since/'):
            # P2P incremental sync: full-fidelity blocks after <height>,
            # batched. When the batch reaches the sender's tip, the small
            # chain-state fields (balances, known_miners, difficulty,
            # synthetic UTXOs, mempool) are included so the peer converges
            # completely — a ~KB alternative to the 31 MB snapshot.
            try:
                start = int(path.rsplit('/', 1)[-1])
            except ValueError:
                self.json_error(400, "Invalid height")
                return
            if start < 0 or start > len(self.chain.blocks):
                self.json_error(400, f"height out of range (0..{len(self.chain.blocks)})")
                return
            BATCH = 64
            batch_blocks = self.chain.blocks[start:start + BATCH]
            resp = {
                "from_height": start,
                "count": len(batch_blocks),
                "tip_height": len(self.chain.blocks) - 1,
                "blocks": [_block_to_disk_dict(b) for b in batch_blocks],
            }
            if start + len(batch_blocks) >= len(self.chain.blocks):
                # Batch reaches our tip: attach authoritative small state
                resp["state"] = {
                    "balances": self.chain.balances,
                    "known_miners": [m.hex() for m in self.chain.known_miners],
                    "current_difficulty": self.chain.current_difficulty,
                    "synthetic_utxos": getattr(self.chain, 'synthetic_utxos', []),
                    "best_hash": (self.chain.blocks[-1].header.hash.hex()
                                  if self.chain.blocks else None),
                }
            self.json_response(resp)

        elif path.startswith('/api/v1/block/'):
            try:
                height = int(path.split('/')[-1])
                block = self.chain.get_block(height)
                if block:
                    self.json_response(block)
                else:
                    self.json_error(404, "Block not found")
            except ValueError:
                self.json_error(400, "Invalid block height")

        elif path == '/api/v1/mining/work':
            # Track the polling miner FIRST (2026-12-13): this is the node's
            # transport truth — "who mines through me". It must run even when
            # the poll is then relayed upstream (the tracking used to sit
            # after the relay return, so gateways never recorded their LAN
            # fleet and the beacon couldn't describe it honestly).
            qs = parse_qs(parsed.query)
            miner_addr = qs.get('address', [''])[0]
            hashrate = int(qs.get('hashrate', ['0'])[0])
            if miner_addr:
                miner_id = miner_addr.encode()[:6]
                key = miner_id.hex()
                if not hasattr(self.chain, 'miner_stats'):
                    self.chain.miner_stats = {}
                if key not in self.chain.miner_stats:
                    self.chain.miner_stats[key] = {
                        'address': miner_addr,
                        'hashrate': hashrate or 28,
                        'blocks_found': 0,
                        'last_submit': time.time(),
                        'first_seen': time.time(),
                    }
                else:
                    self.chain.miner_stats[key]['last_submit'] = time.time()
                    if hashrate:
                        self.chain.miner_stats[key]['hashrate'] = hashrate

            # Hybrid: prefer work from the upstream tip (strongest chain);
            # if the upstream is unreachable, serve a template from OUR
            # synced tip — the miner keeps working through an outage.
            if (self.relay_url
                    and os.environ.get('QUARTZ_LOCAL_MINE') != '1'
                    and self._do_forward('GET')):
                return
            # Freeze guard (2026-12-10, RESPECIFIED 2026-12-15 per Review
            # 03 §05): emergency stall backstop — see freeze_guard_next_bits.
            # Fixed −1 bit per 60 s while the tip is older than 10× target,
            # clamp [1,32]; replaces the old −2/floor-13 mutation.
            try:
                _gl = getattr(self.chain, '_guard_lock', None)
                if _gl is None:
                    import threading as _th
                    _gl = _th.Lock()
                    self.chain._guard_lock = _gl
                with _gl:
                    _now = time.time()
                    _new_bits = freeze_guard_next_bits(
                        self.chain.current_difficulty,
                        self.chain.blocks[-1].header.timestamp,
                        _now,
                        TESTNET_BLOCK_TIME,
                        getattr(self.chain, '_last_guard_descend', 0))
                    if _new_bits is not None:
                        _old = self.chain.current_difficulty
                        self.chain.consensus.current_difficulty = _new_bits
                        self.chain.current_difficulty = _new_bits
                        self.chain._last_guard_descend = _now
                        _tip_age = _now - self.chain.blocks[-1].header.timestamp
                        _log_adj({'source': 'freeze-guard',
                                  'height': len(self.chain.blocks) - 1,
                                  'old_bits': _old, 'new_bits': _new_bits,
                                  'tip_age_s': int(_tip_age)})
                        print(f"🧊 freeze guard: tip {_tip_age:.0f}s old at "
                              f"difficulty {_old} — descended to {_new_bits}")
            except Exception:
                pass
            # Return block template for ESP32 miners
            height = len(self.chain.blocks)
            prev_block = self.chain.blocks[-1]
            miner_reward = get_miner_reward(height)

            if P1_MODE in ('templates', 'adopt'):
                # P1 verification cutover: serve REAL block templates — a
                # merkle-bound coinbase paying this board + pending txs. The
                # board hashes the 80-byte header verbatim; on submit the
                # cached template is reconstructed and adopted (adopt mode).
                # 2026-12-13 cadence fix: the build span runs under
                # _tpl_build_lock so a poll can never observe a half-adopted
                # tip (previously a poll landing inside an adoption could
                # serve a template on the pre-adopt tip — stranded work).
                # The response WRITE stays outside the lock: TCP backpressure
                # from a stalled board must never block adoptions.
                with self.chain._tpl_build_lock:
                    _mid = (miner_addr.encode()[:6] if miner_addr
                            else bytes([0xAA, 0xBB, 0xCC, 0x01, 0x00, 0x06]))
                    _tpl_block = self.chain.consensus.build_block_template(
                        _mid, miner_addr=miner_addr or None)
                    # Difficulty single-source-of-truth: the served target_bits
                    # and the header's embedded field must BOTH be the chain's
                    # current difficulty — build_block_template embeds
                    # get_expected_difficulty(height), whose gap-history
                    # computation diverges during stalls (11 vs 13).
                    _tpl_block.header.difficulty_target = self.chain.current_difficulty
                    # Equal-race (2026-12-16): per-miner difficulty — fast
                    # hardware gets proportionally harder puzzles so every
                    # identity wins equally often (Kolka pattern). shadow
                    # mode only logs; on mode serves calibrated bits. The
                    # 30/h accepted-block cap stays the Sybil backstop.
                    _eq_bits, _eq_info = calib_target_bits(
                        self.chain, miner_addr, self.chain.current_difficulty)
                    if _eq_info is not None:
                        _log_adj({'source': 'equal-race',
                                  'mode': QUARTZ_EQUAL_RACE,
                                  'height': len(self.chain.blocks) - 1,
                                  **_eq_info})
                    if QUARTZ_EQUAL_RACE == 'on' and _eq_info is not None:
                        _tpl_block.header.difficulty_target = _eq_bits
                        # QIP-0001 commit-bits: commit the calibration
                        # receipt in the coinbase data carrier BEFORE the
                        # header is hashed — merkle-bound, chain-visible,
                        # and the exact input set the consensus rule
                        # recomputes from. The damping state (last_served)
                        # already comes from the miner's prior on-chain
                        # receipt via _receipt_index, so serve-time and
                        # replay-time decisions are identical.
                        try:
                            _tpl_block.transactions[0].data = encode_receipt(
                                _eq_info['rate_q'] / 256.0,
                                _eq_info['window_s'],
                                _eq_info['n_active'],
                                _eq_info['default_bits'],
                                _eq_info['alpha_q'],
                                _eq_info['job_bits'])
                            _tpl_block.build_header()
                        except Exception as _qip_err:
                            print(f"⚠️ QIP-0001 receipt commit failed: {_qip_err} — "
                                  f"serving un-calibrated default instead")
                            _tpl_block.header.difficulty_target = self.chain.current_difficulty
                            _tpl_block.build_header()
                    # Attach pending messages as zero-fee data-carrier txs (same
                    # rule as mine_block). P1 adopt reconstructs the adopted block
                    # from this cached template, so carriers must be merkle-bound
                    # HERE — mine_block's attach path only fires when the seed's
                    # own simulator wins a block, which the fleet never lets
                    # happen (2026-12-12: messages queued since the adopt flip
                    # never confirmed).
                    _pending = getattr(self.chain, '_pending_msgs', [])
                    if _pending:
                        _carriers = []
                        for entry in list(_pending):
                            if (len(_tpl_block.transactions)
                                    + len(_carriers) + 1 >= MAX_BLOCK_TXS):
                                break
                            _ctx = _msg_entry_to_tx(entry)
                            if any(t.txid == _ctx.txid for t in _carriers):
                                continue
                            _carriers.append(_ctx)
                        if _carriers:
                            _tpl_block.transactions = (list(_tpl_block.transactions)
                                                       + _carriers)
                            _tpl_block.build_header()
                            print(f"📨 tpl: attached {len(_carriers)} message "
                                  f"carrier(s)")
                    _hdr = _tpl_block.header.serialize()
                    # Key templates by the nonce-field-free prefix [0:76]: C3
                    # boards embed the found nonce in the field on submit; WROOM
                    # boards submit it as served (0). [0:76] matches both.
                    _tpl_key = _hdr[:76].hex()
                    _tpls = getattr(self.chain, '_p1_templates', None)
                    if _tpls is None:
                        _tpls = self.chain._p1_templates = {}
                    _tpls[_tpl_key] = {
                        'block': _tpl_block,
                        # 2026-12-16 equal-race: the SERVED difficulty —
                        # the adopt path validates against this, not the
                        # chain default (per-miner difficulty support).
                        'target_bits': _tpl_block.header.difficulty_target,
                        # 2026-12-13: keep the raw served bytes — the adopt
                        # path matches submissions by byte-slice compare
                        # (prev_hash + merkle) WITHOUT re-serializing every
                        # cached template per submit (the old linear scan
                        # serialized ~10k templates per submit).
                        'hdr_bytes': _hdr,
                        'served_at': time.time(),
                        'served_height': len(self.chain.blocks),
                        'address': miner_addr or '',
                    }
                    if len(_tpls) > 12000:
                        # Retention must outlast the boards' find windows
                        # (~5-10 min/board; a full find window at difficulty
                        # 13 ≈ 315s) — 1h age cutoff + the count backstop.
                        _cut = time.time() - 3600
                        _old = [_k for _k, _t in _tpls.items()
                                if _t.get('served_at', 0) < _cut]
                        for _k in _old[:3000]:
                            _tpls.pop(_k, None)
                        if len(_tpls) > 12000:
                            for _k in list(_tpls)[:3000]:
                                _tpls.pop(_k, None)
                    _job_id = "tpl_" + _tpl_key[:24]

                    # Feed the stage-1 verify lane so share stats stay meaningful
                    _sj = getattr(self.chain, '_served_jobs', None)
                    if _sj is None:
                        _sj = self.chain._served_jobs = {}
                    _sj[_job_id] = {
                        'header_bytes': _hdr,
                        'target_bits': _tpl_block.header.difficulty_target,
                        'served_at': time.time(),
                        'served_height': len(self.chain.blocks),
                    }
                    if len(_sj) > 12000:
                        _cut = time.time() - 3600
                        _old = [_k for _k, _t in _sj.items()
                                if _t.get('served_at', 0) < _cut]
                        for _k in _old[:3000]:
                            _sj.pop(_k, None)
                        if len(_sj) > 12000:
                            for _k in list(_sj)[:3000]:
                                _sj.pop(_k, None)

                    # Capture every response field INSIDE the lock so the
                    # emitted values all describe the same tip.
                    _resp = {
                        "job_id": _job_id,
                        "height": len(self.chain.blocks),
                        "header": _hdr.hex(),
                        "target_bits": _tpl_block.header.difficulty_target,
                        "reward_qz": get_miner_reward(len(self.chain.blocks)) / 1e8,
                        "prev_hash": _tpl_block.header.prev_block_hash.hex()[:16],
                        # 2026-12-13 v090 groundwork: tip metadata so future
                        # firmware can discard stale work instantly on a tip
                        # change (today's boards ignore unknown JSON keys).
                        "tip_height": len(self.chain.blocks) - 1,
                        "served_at": int(time.time()),
                        "tip_age_s": round(
                            time.time() - self.chain.blocks[-1].header.timestamp, 1),
                    }

                self.json_response(_resp)
                return

            header = BlockHeader(
                version=1,
                prev_block_hash=prev_block.header.hash,
                timestamp=int(time.time()),
                difficulty_target=self.chain.current_difficulty,
            )
            header_bytes = struct.pack('<I32s32sIII',
                header.version,
                header.prev_block_hash,
                b'\x00' * 32,
                header.timestamp,
                header.difficulty_target,
                0,
            )

            _job_id = f"job_{height}_{int(time.time())}"

            # P1 stage 1 (2026-12-11): track served jobs so /mining/submit
            # can verify shares against what we actually served.
            _jobs = getattr(self.chain, '_served_jobs', None)
            if _jobs is None:
                _jobs = self.chain._served_jobs = {}
            _jobs[_job_id] = {
                'header_bytes': header_bytes,
                'target_bits': self.chain.current_difficulty,
                'served_at': time.time(),
                'served_height': height,
            }
            if len(_jobs) > 12000:
                # Boards mine a served job for MINUTES (per-board find time
                # ≈ 10 min at difficulty 14) and their submits reference the
                # ORIGINAL job_id — retention must outlast the find window.
                # ~10 jobs/s served → 12000 ≈ 20+ min of history.
                for _k in list(_jobs)[:3000]:
                    _jobs.pop(_k, None)

            self.json_response({
                "job_id": _job_id,
                "height": height,
                "header": header_bytes.hex(),
                "target_bits": self.chain.current_difficulty,
                "reward_qz": miner_reward / 1e8,
                "prev_hash": prev_block.header.hash.hex()[:16],
            })

        elif path == '/api/v1/messages':
            # Recent messages from recent blocks + pending
            messages = []

            # Pending messages (not yet in a block)
            if hasattr(self.chain, '_pending_msgs'):
                for msg in self.chain._pending_msgs:
                    messages.append({
                        "txid": msg['txid'],
                        "block": None,
                        "from": msg.get('from', ''),
                        "to": msg.get('to', ''),
                        "data_text": msg['text'],
                        "timestamp": int(msg['timestamp']),
                        "confirmed": False,
                    })

            # Confirmed messages from recent blocks (data-carrier
            # envelopes — parsed so from/to survive confirmation)
            for i, block in enumerate(reversed(self.chain.blocks[-50:])):
                block_height = len(self.chain.blocks) - 1 - i
                for tx in block.transactions:
                    if getattr(tx, 'data', None) and len(tx.data) > 0:
                        m_from, m_to, m_text = _parse_msg_envelope(tx.data)
                        messages.append({
                            "txid": tx.txid.hex()[:16],
                            "block": block_height,
                            "from": m_from,
                            "to": m_to,
                            "data_hex": tx.data.hex(),
                            "data_text": m_text[:160],
                            "timestamp": block.header.timestamp,
                            "confirmed": True,
                        })

            self.json_response({"messages": messages, "count": len(messages)})

        elif path.startswith('/api/v1/address/'):
            # Check if this is a txs sub-path: /api/v1/address/<addr>/txs
            parts = path.split('/')
            address = parts[4] if len(parts) > 4 else ''

            if len(parts) > 5 and parts[5] == 'txs':
                # Payment check endpoint for ESP32
                # Returns simplified tx list for pay.c polling
                addr_info = self.chain.get_address(address)

                # Check for query params (min_amount)
                qs = parse_qs(parsed.query)
                min_amount = int(qs.get('min_amount', [0])[0])

                matching_txs = []
                for tx in addr_info.get('transactions', []):
                    # Payments received only: outgoing entries carry negative
                    # signed deltas and are excluded (min_amount >= 0 check + direction)
                    if tx.get('direction', 'in') == 'out':
                        continue
                    if tx['amount_sats'] >= min_amount:
                        matching_txs.append({
                            'txid': tx['txid'],
                            'amount': tx['amount_sats'],
                            'amount_qz': tx.get('amount_qz', tx['amount_sats'] / 1e8),
                            'confirmations': max(1, len(self.chain.blocks) - tx.get('block', 0)),
                            'timestamp': tx.get('timestamp', 0),
                            'block': tx.get('block', 0),
                            'counterparty': tx.get('counterparty', ''),
                            'pending': False,
                        })

                # v080 follow-up (2026-08-31 evening): boards have ~2 KB HTTP
                # buffers — a fat history overflowed them (block rewards ≥
                # min_amount all count) and the firmware polled blind.
                # Newest-first, capped, so watch responses stay compact.
                # Pending (0-conf) entries are appended after this cap, so
                # fresh payments are always present.
                # Keep the newest 4 confirmed, oldest-first order preserved —
                # the firmware's arm snapshot takes the LAST txid in the
                # response, so the final entry must be the newest existing tx.
                matching_txs = matching_txs[-4:]

                # 0-conf: include mempool txs paying this address the moment
                # /send validates them — watchers (paywall page, ESP32 relay)
                # can trigger instantly instead of waiting for block inclusion.
                # Entries carry confirmations: 0 + pending: true; v079 firmware
                # ignores them (needs >= 1), so this changes nothing for boards
                # until firmware opts in.
                try:
                    from quartz.crypto import public_key_to_address as _pk2a
                    cons = getattr(self.chain, 'consensus', None)
                    if cons is not None and hasattr(getattr(cons, 'mempool', None), 'list_txs'):
                        pending_txs = [(e.tx, int(getattr(e, 'received_at', 0) or 0))
                                       for e in cons.mempool.list_txs()]
                    else:
                        pending_txs = [(t, int(time.time()))
                                       for t in getattr(self.chain, 'mempool', [])]
                    for tx, ts in pending_txs:
                        try:
                            sender = _pk2a(tx.inputs[0][3])
                        except Exception:
                            sender = ''
                        for amt, addr_b in tx.outputs:
                            if addr_b.decode(errors='ignore') != address:
                                continue
                            if amt < min_amount:
                                continue
                            matching_txs.append({
                                'txid': tx.txid.hex(),
                                'amount': amt,
                                'amount_qz': amt / 1e8,
                                'confirmations': 0,
                                'timestamp': ts,
                                'block': -1,
                                'counterparty': sender,
                                'pending': True,
                            })
                except Exception:
                    pass

                self.json_response({
                    'address': address,
                    'balance_sats': addr_info['balance_sats'],
                    'txs': matching_txs,
                    'count': len(matching_txs),
                })
            else:
                self.json_response(self.chain.get_address(address))

        elif path == '/api/v1/inference/models':
            self.handle_inference_models()

        elif path.startswith('/api/v1/inference/result/'):
            self.handle_inference_result(path.split('/')[-1])

        elif path == '/api/v1/mining/verify-stats':
            # P1 stage 1 (2026-12-11): verification-mode share stats
            stats = getattr(self.chain, '_verify_stats', None)
            if stats is None:
                self.json_response({"mode": "P1-stage1-verify-only", "shares": 0,
                                    "note": "no shares verified yet"})
            else:
                self.json_response(stats)

        elif path == '/api/v1/dev-fund':
            # 2026-12-20: honesty fix. The dev fund was killed
            # (get_dev_fund_reward is permanently 0). The old payload served a
            # fabricated "5% allocation / 4-year vesting / 50K bug bounty"
            # spec against whatever opt-in wallet file existed — including a
            # plain miner wallet. Serve the truth.
            info = self.chain.get_chain_info()
            self.json_response({
                "dev_fund": "none",
                "allocation_pct": 0,
                "note": ("Dev fund killed: dev_fund_reward is permanently 0 "
                         "and no dev wallet is configured on this node. Any "
                         "historical dev-wallet fields were opt-in miner "
                         "wallets, not a dev fund."),
            })

        elif path == '/api/v1/miners':
            miners = []
            for m in DEMO_MINERS + REAL_MINERS:
                addr = m.get('address') or hashlib.sha256(m['id']).hexdigest()[:34]
                miners.append({
                    "id": m['id'].hex(),
                    "name": m['name'],
                    "address": addr,
                    "balance_qz": self.chain.balances.get(addr, 0) / 1e8,
                    "early_adopter": m['id'] in self.chain.known_miners,
                    "simulated": 'address' not in m,
                })
            self.json_response({"miners": miners, "count": len(miners)})

        elif path == '/api/v1/miners/active':
            """Real hardware miners, two sources:
            transport entries (boards that polled THIS node — the live and
            recently-silent fleet) and chain-known addresses (won blocks on
            this chain but never polled here — rendered stale so the graph
            shows the full fleet roster). The beacon filters to transport
            only, so a node that serves nobody claims nobody (the
            2026-12-13 topology fix preserved)."""
            stats = getattr(self.chain, 'miner_stats', {})
            wins = getattr(self.chain, 'coinbase_wins', {})
            now = time.time()
            miners = []
            _seen = set()
            for key, v in stats.items():
                # blocks_found = coinbase-scan lifetime (at load, incl. wins
                # synced from peers) + adopted wins since boot (2026-12-13).
                _bf = (wins.get(key, {}).get('blocks_found', 0)
                       + v.get('blocks_found', 0))
                miners.append({
                    'id': key,
                    'address': v.get('address', ''),
                    'hashrate': v.get('hashrate', 0),
                    'blocks_found': _bf,
                    'last_submit_ago_s': int(now - v.get('last_submit', 0)),
                    'uptime_s': int(now - v.get('first_seen', now)),
                    'source': 'transport',
                })
                _seen.add(key)
            # 2026-12-13: chain-known addresses that never polled THIS node
            # render as stale entries — the fleet roster stays complete
            # across restarts without re-introducing the chain-absorbed
            # "active" fakes (hashrate 0, ages from chain truth).
            for key, w in wins.items():
                if key in _seen:
                    continue
                miners.append({
                    'id': key,
                    'address': w.get('address', ''),
                    'hashrate': 0,
                    'blocks_found': w.get('blocks_found', 0),
                    'last_submit_ago_s': int(now - w.get('last_submit', 0)),
                    'uptime_s': int(now - w.get('first_seen', now)),
                    'source': 'chain',
                })
            total_hps = sum(m['hashrate'] for m in miners)
            self.json_response({
                'miners': miners,
                'count': len(miners),
                'total_hashrate': total_hps,
            })

        elif path == '/api/v1/coordinators':
            """Coordinator list (2026-12-29): wallets allowed to hand in other
            boards' finds. Read-only — the file is managed by hand."""
            _cs = sorted(_load_coordinators())
            self.json_response({'coordinators': _cs, 'count': len(_cs)})

        elif path == '/api/v1/mesh/edges':
            """Observed ESP-NOW mesh relay edges (2026-12-13): (finder,
            relayer) pairs recorded when a mesh-relayed submission
            content-matches a served template — the relayer submitted under
            its own wallet, the coinbase pays the finder. TTL'd to the live
            window: this is 'who moved whose work recently', not a
            guaranteed link map (finds that die inside the mesh never
            reach a node, and work polls don't ride ESP-NOW today)."""
            _re = getattr(self.chain, 'relay_edges', {})
            _nowe = time.time()
            _edges = []
            for _e in _re.values():
                if _nowe - _e['last_ts'] > _MESH_EDGE_TTL_S:
                    continue
                _edges.append({
                    'finder': _e['finder'],
                    'relayer': _e['relayer'],
                    'count': _e['count'],
                    'last_height': _e.get('last_height'),
                    'last_ago_s': int(_nowe - _e['last_ts']),
                })
            _edges.sort(key=lambda x: -x['count'])
            self.json_response({'edges': _edges, 'count': len(_edges)})

        elif path.startswith('/api/v1/miner/') and path.endswith('/stats'):
            """GET /api/v1/miner/{address}/stats — mining stats by WALLET
            address (API-first Miner view; BLE is the local panel).

            On-chain half: scan blocks whose coinbase pays this address
            (coinbase v2 embeds the payout — any node derives it from block
            data alone). Live half: the node's miner_stats (self-reported
            hashrate from /mining/work + /mining/submit, 10-min staleness).
            """
            parts = path.split('/')
            address = parts[4] if len(parts) > 4 else ''
            addr_b = address.encode()

            blocks_mined = 0
            rewards_total = 0
            last_height = None
            last_time = None
            first_time = None
            for i, block in enumerate(self.chain.blocks):
                if not block.transactions:
                    continue
                # Coinbase is always transactions[0]
                amt = sum(a for a, script in block.transactions[0].outputs
                          if script == addr_b)
                if amt > 0:
                    blocks_mined += 1
                    rewards_total += amt
                    ts = block.header.timestamp
                    last_height = i
                    last_time = ts
                    if first_time is None:
                        first_time = ts

            # Live (volatile) stats — self-reported via /mining/work
            live = {'hashrate': 0, 'online': False,
                    'last_submit_ago_s': None, 'uptime_s': 0}
            now = time.time()
            for v in getattr(self.chain, 'miner_stats', {}).values():
                if v.get('address', '') == address:
                    ago = now - v.get('last_submit', 0)
                    live = {
                        'hashrate': v.get('hashrate', 0),
                        'last_submit_ago_s': int(ago),
                        'uptime_s': int(now - v.get('first_seen', now)),
                        'online': ago <= 600,
                    }
                    break

            self.json_response({
                'address': address,
                'blocks_mined': blocks_mined,
                'rewards_total_sats': rewards_total,
                'rewards_total_qz': rewards_total / 1e8,
                'last_block_height': last_height,
                'last_block_time': last_time,
                'first_block_time': first_time,
                'chain_height': len(self.chain.blocks) - 1,
                'live': live,
            })

        elif path == '/api/v1/ota/manifest':
            self._ota_serve_manifest()

        elif path.startswith('/api/v1/ota/bins/'):
            self._ota_serve_bin(path[len('/api/v1/ota/bins/'):])

        else:
            self.json_error(404, "Not found")

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip('/')

        # 2026-12-27: body-size cap — an oversized body is refused with 413
        # before a byte of it is read, on the local handlers and on the
        # relay path alike (see MAX_POST_BODY_BYTES for the number).
        content_length = int(self.headers.get('Content-Length', 0) or 0)
        if content_length > MAX_POST_BODY_BYTES:
            self.json_error(413, f"Request body too large (limit {MAX_POST_BODY_BYTES} bytes)")
            return

        # Relay BEFORE reading the body — _relay_request consumes it itself
        if self._should_relay(path):
            self._relay_request('POST')
            return

        body = {}
        if content_length > 0:
            try:
                body = json.loads(self.rfile.read(content_length))
            except:
                pass

        if path == '/api/v1/messages/send':
            # Send a message via an on-chain data-carrier transaction.
            # Queued in _pending_msgs; the block builder attaches the
            # carrier tx to the next mined block (zero-fee, no UTXO impact).
            # v2026-12-12: rate-limited + queue-capped — the queue was
            # unbounded before (spam fills pending_msgs.json; carrier
            # slots drain at ~10/block).
            # v2026-12-27: the client address comes from _client_ip — the
            # first X-Forwarded-For value used to be believed, and the
            # client chooses it.
            ip = _client_ip(self)
            _ok, _wait = MSG_RATE_MIN.allow(ip)
            if not _ok:
                self.json_error(429, f'Rate limit: 10 messages/min — '
                                     f'retry in ~{max(_wait, 1)}s')
                return
            _ok, _wait = MSG_RATE_HOUR.allow(ip)
            if not _ok:
                self.json_error(429, f'Rate limit: 60 messages/hour — '
                                     f'retry in ~{max(_wait // 60, 1)} min')
                return
            sender = body.get('from', 'anonymous')
            recipient = body.get('to', '')
            text = body.get('text', '')

            if not text:
                self.json_error(400, "Missing text")
                return
            if len(text) > 160:
                self.json_error(400, "Message too long (160 chars max)")
                return
            if len(sender) > 64 or len(recipient) > 64:
                self.json_error(400, "from/to too long (64 chars max)")
                return

            entry = {
                "txid": "",  # carrier txid — filled below
                "from": sender,
                "to": recipient,
                "text": text,
                "timestamp": time.time(),
            }
            tx = _msg_entry_to_tx(entry)
            if len(tx.data) > TX_DATA_LIMIT:
                self.json_error(400, f"Message too long for on-chain carrier "
                                     f"({len(tx.data)} bytes > {TX_DATA_LIMIT})")
                return
            entry["txid"] = tx.txid.hex()[:16]

            with self.chain._save_lock:
                if not hasattr(self.chain, '_pending_msgs'):
                    self.chain._pending_msgs = []
                if len(self.chain._pending_msgs) >= PENDING_MSGS_MAX:
                    self.json_error(429, f"Message queue full "
                                         f"({len(self.chain._pending_msgs)} pending) — try again soon")
                    return
                self.chain._pending_msgs.append(entry)
                # Persist immediately so messages (incl. name registrations)
                # survive node restarts — small delta file, not the 20 MB chain.
                self.chain.save_pending_msgs()

            self.json_response({
                "status": "queued",
                "txid": tx.txid.hex()[:16],
                "text": text,
                "confirmations": 0,
                "est_confirm_seconds": 30,
            })

        elif path == '/api/v1/nodes/register':
            # Anonymous node beacon (2026-12-11): nodes self-register for the
            # public network graph — {node_id, role, height}, node_id being
            # a random per-node hex tag (no identity). Self-reported by
            # design; per-IP rate-limited in memory only (IPs are never
            # stored or shown); entries expire after 1h without a beacon.
            # NOTE: `body` is parsed upstream in do_POST — never re-read
            # self.rfile here (an exhausted stream blocks forever).
            _nid = str(body.get('node_id', ''))[:32]
            _role = str(body.get('role', 'standby'))[:16]
            try:
                _h = max(0, min(10**9, int(body.get('height', 0))))
            except Exception:
                _h = 0
            _miners_raw = str(body.get('miners', ''))[:2000]
            _miners = []
            for _pair in _miners_raw.split(','):
                if ':' in _pair:
                    _a, _r = _pair.split(':', 1)
                    if _a:
                        _miners.append({'addr': _a, 'hashrate': _r})
            _hexok = len(_nid) >= 8 and all(c in '0123456789abcdef' for c in _nid)
            if not _hexok or _role not in ('gateway', 'standby', 'seed'):
                self.json_error(400, 'node_id must be 8-32 hex chars; role gateway|standby|seed')
                return
            if not hasattr(self.chain, 'node_registry'):
                self.chain.node_registry = _load_node_registry()
            _reg = self.chain.node_registry
            _now = time.time()
            _rate = getattr(self.chain, '_node_reg_rate', None)
            if _rate is None:
                _rate = self.chain._node_reg_rate = {}
            if len(_rate) > 10000:
                _rate.clear()
            # Same rate-limit key as the GET variant above (_client_ip).
            _client = _client_ip(self)
            if _now - _rate.get(_client, 0) < 20:
                self.json_error(429, 'slow down')
                return
            _rate[_client] = _now
            _entry = _reg.get(_nid, {'first_seen': _now})
            _entry.update({'role': _role, 'height': _h, 'last_seen': _now,
                           'miners': _miners})
            _reg[_nid] = _entry
            for _k in [k for k, v in _reg.items() if _now - v.get('last_seen', 0) > 3600]:
                _reg.pop(_k)
            _save_node_registry(_reg)
            self.json_response({'ok': True, 'nodes': len(_reg)})

        elif path == '/api/v1/mining/register':
            # 2026-12-14: self-service registration — the web-esptool flow.
            # {address, key} → the miner registry + the allowlist. Open on the
            # testnet; the throttle bounds every registered identity equally.
            # (do_POST parsed the body at the top — use it; the stream is
            # already consumed, so DO NOT re-read it.)
            _addr = str(body.get('address', ''))
            _key = str(body.get('key', ''))
            # 2026-12-27: the address must BE one (format + checksum; the
            # length bound keeps the base58 decode cheap) and the key must
            # be exactly 64 hexadecimal characters. Nothing else changes:
            # registration stays open, no proof of hardware is required.
            from quartz.crypto import validate_address
            if not _addr or len(_addr) > 64 or not validate_address(_addr):
                self.json_error(400, "valid Quartz address required")
                return
            if len(_key) != 64 or any(c not in '0123456789abcdefABCDEF' for c in _key):
                self.json_error(400, "address + 64-hex key required")
                return
            # One registration at a time, and each file replaced whole —
            # two registrations at once used to interleave their writes.
            # The key file goes first: an address is never allowlisted
            # without its key. The loaders' caches are not edited in place;
            # they are marked stale and re-read once the files are on disk.
            with _MINER_REG_LOCK:
                _km = dict(_load_miner_keys())
                if _addr in _load_coordinators() and _addr not in _load_allowed_miners():
                    self.json_error(409, "Address is a coordinator — coordinators do not mine")
                    return
                if _addr in _km and _km[_addr] != _key:
                    self.json_error(409, "Address already registered with a different key")
                    return
                _km[_addr] = _key
                _miner_keys_cache['mtime'] = None
                _allowed_cache['mtime'] = None
                try:
                    _write_json_private(MINER_KEYS_PATH, _km)
                    _al = set(_load_allowed_miners())
                    if _addr not in _al:
                        _write_json_private(ALLOWED_MINERS_PATH,
                                            {'addresses': sorted(_al | {_addr})})
                except OSError as e:
                    print("⛏ REGISTER failed for %s (%s)" % (_addr[:16], e), flush=True)
                    self.json_error(500, "registration could not be saved - retry")
                    return
                _load_miner_keys()
                _load_allowed_miners()
            print("⛏ REGISTERED: %s (keyed gates active)" % _addr[:16], flush=True)
            self.json_response({"status": "registered", "address": _addr})

        elif path == '/api/v1/mining/submit':
            # Hybrid submit: relay-first (block built at the strongest tip
            # → fewest orphans); if the upstream is unreachable, build the
            # block LOCALLY on our synced tip (autonomy failover — the
            # chain keeps growing through a seed outage, and our p2p peers
            # will adopt whichever branch gets furthest ahead).
            if (self.relay_url
                    and os.environ.get('QUARTZ_LOCAL_MINE') != '1'):
                raw = json.dumps(body).encode()
                if self._do_forward('POST', raw):
                    return
                print("⛏ upstream unreachable — building block locally "
                      "(autonomy failover)", flush=True)

            # ESP32 miner submitting a found nonce
            job_id = body.get('job_id', '')
            nonce = body.get('nonce', 0)
            header_hex = body.get('header', '')
            miner_addr = body.get('address', '')
            hashrate = body.get('hashrate', 0)
            puf_attestation = body.get('puf_attestation', '')

            # 2026-12-14: registered-miners allowlist — the emulator-problem
            # fix. Blocks from addresses not on the hardware track's registry
            # never land (the emulator can poll all it wants; its submits are
            # rejected at the door, before any PoW verification).
            _miners_now = _load_allowed_miners()
            _coord_now = _load_coordinators()
            if miner_addr not in _miners_now and miner_addr not in _coord_now:
                print("⛏ SUBMIT REJECTED: %s not registered (allowlist)"
                      % miner_addr[:16], flush=True)
                self.json_error(403, "Address not registered — contact the hardware track")
                return

            # 2026-12-14 v2: keyed-gate verification — addresses with a
            # registered mining key must carry a valid keyed HMAC chain.
            # A GPU/emulator without the registered key cannot produce one.
            _mk = _load_miner_keys().get(miner_addr)
            if _mk:
                _gates_hex = body.get('gates', '')
                _passed = False
                _dbg_gates = {}
                try:
                    from quartz.crystal_hash import crystal_hash_firmware
                    _hb = bytes.fromhex(header_hex) if header_hex else b''
                    if len(_hb) == 80 and _gates_hex:
                        for _sz in (16384, 32768, 262144):
                            _gates = []
                            _vh = crystal_hash_firmware(
                                _hb, int(nonce), scratchpad_size=_sz,
                                device_key=bytes.fromhex(_mk),
                                gate_states_out=_gates)
                            _dbg_gates[_sz] = ''.join(_gates)[:16]
                            if ''.join(_gates) == _gates_hex.lower():
                                _passed = True
                                break
                except Exception as _e:
                    print("⛏ keyed verify error: %s" % _e, flush=True)
                if not _passed:
                    print("⛏ SUBMIT REJECTED (DEBUG): %s hdr=%s nonce=%s sub_gates=%s(%d) computed=%s"
                          % (miner_addr[:16], (header_hex or '')[:16], nonce,
                             (_gates_hex or '')[:16], len(_gates_hex or ''),
                             _dbg_gates), flush=True)
                    self.json_error(403, "Gate chain verification failed")
                    return

            # The throttle: per-identity accepted-submission caps — board-plausible
            # rates. A CPU fleet gets clamped to the same ceiling as honest boards.
            _rl = _rate_limits.setdefault(miner_addr, [])
            _now = time.time()
            while _rl and _rl[0] < _now - RATE_WINDOW_S:
                _rl.pop(0)
            if len(_rl) >= RATE_LIMIT_PER_HOUR:
                print("⛏ SUBMIT REJECTED: %s rate-limited (%d landed blocks this hour)"
                      % (miner_addr[:16], len(_rl)), flush=True)
                self.json_error(429, "Rate limit exceeded — too many accepted blocks this hour")
                return
            # (allowance is consumed only when a block LANDS — the append moved to the adoption-success path; incident 2026-12-14)

            # Use wallet address as miner identifier (unique per device)
            if miner_addr:
                miner_id = miner_addr.encode()[:6]
            else:
                miner_id = bytes([0xAA, 0xBB, 0xCC, 0x01, 0x00, 0x06])

            # Track real-time stats per miner
            if not hasattr(self.chain, 'miner_stats'):
                self.chain.miner_stats = {}
            key = miner_id.hex()
            if key not in self.chain.miner_stats:
                self.chain.miner_stats[key] = {
                    'address': miner_addr,
                    'hashrate': hashrate,
                    'blocks_found': 0,
                    'last_submit': time.time(),
                    'first_seen': time.time(),
                }
            self.chain.miner_stats[key]['hashrate'] = min(hashrate or self.chain.miner_stats[key].get('hashrate', 28), 5000)  # clamp: fake self-reports painted the graph gray + poisoned the controller (incident 2026-12-14)
            self.chain.miner_stats[key]['last_submit'] = time.time()
            # blocks_found moved to the ADOPTION success path (2026-12-12):
            # counting submits made the graph's "blocks" label show share
            # counts, not real wins (R8kfau displayed 38 with 10 actual wins).

            # P1 stage 1 (2026-12-11): verify-only share checking — measure
            # what would pass verification without touching block building.
            try:
                _p1_verify_share(self.chain, job_id, nonce, header_hex, miner_addr)
            except Exception:
                _vs = getattr(self.chain, '_verify_stats', None)
                if _vs is not None:
                    _vs['verify_errors'] = _vs.get('verify_errors', 0) + 1

            if P1_MODE == 'adopt':
                # P1 ADOPTION FLIP (2026-12-11): the server does NOT mine.
                # The submitted (header, nonce) must match a template we
                # served; the block is reconstructed from the cached template
                # and accepted only if consensus validates it — CrystalHash
                # PoW (as-mined reconstruction), linkage, coinbase height
                # commit, merkle, tx rules: the full validate_block gauntlet.
                header_bytes = bytes.fromhex(header_hex) if header_hex else b''
                _tpls = getattr(self.chain, '_p1_templates', None) or {}
                # 2026-12-13 adoption-integrity fix — the whole match →
                # accept → mirror span runs under _tpl_build_lock:
                #   * concurrent submits (finder + ~7 mesh relays of the
                #     same find) previously raced dict iteration and chain
                #     state; ~54 finds/day died inside
                #     "RuntimeError: dictionary changed size during
                #     iteration" (500 to the board, find lost),
                #   * a poll landing inside the old unguarded adopt span
                #     could serve a template built from a half-adopted tip.
                # The HTTP response WRITES stay OUTSIDE the lock.
                _tpl = None
                _relay_tpl = None
                _reject = None
                _n = None
                _is_valid = None
                _reject_reason = None
                _success = None
                with self.chain._tpl_build_lock:
                    # Match the submission to a served template BY CONTENT:
                    # prev_hash + merkle (+ requesting address preferred).
                    # The C3 boards drift the header timestamp and embed the
                    # nonce in-field during scanning — those fields can't
                    # participate in the match; prev+merkle identify the
                    # template uniquely (per-board coinbase ⇒ per-board
                    # merkle). Iteration runs over a list() SNAPSHOT: the
                    # work handler inserts templates concurrently and dict
                    # mutation during iteration is what crashed before.
                    # Byte-slice compare on the stored hdr_bytes replaces
                    # the per-entry header.serialize() (~10k serializes per
                    # submit before this fix).
                    if len(header_bytes) == 80:
                        _ph = header_bytes[4:36]
                        _mk = header_bytes[36:68]
                        # 2026-12-16 stale-template fix: prev+merkle match
                        # EVERY cached template for this tip+address (the
                        # freeze-guard descent left ratchet-era templates at
                        # bits 15-19 alongside fresh bits-1 ones, all sharing
                        # prev+merkle) — the first-oldest match validated
                        # submits against a dead difficulty ("1 != 19").
                        # The difficulty field [72:76] is stable across
                        # boards (only the timestamp [68:72] drifts), so
                        # prefer an exact-difficulty match, fall back to the
                        # old first-match behavior.
                        _df = header_bytes[72:76]
                        _tpl_inexact = None
                        _relay_exact = None
                        for _t in list(_tpls.values()):
                            _hb = _t.get('hdr_bytes')
                            if _hb is None:
                                try:
                                    _hb = _t['block'].header.serialize()
                                except Exception:
                                    continue
                            if _hb[4:36] == _ph and _hb[36:68] == _mk:
                                _exact = (_hb[72:76] == _df)
                                if _t.get('address') == (miner_addr or ''):
                                    if _exact:
                                        _tpl = _t
                                        break
                                    if _tpl is None and _tpl_inexact is None:
                                        _tpl_inexact = _t
                                elif _exact and _relay_exact is None:
                                    _relay_exact = _t
                                elif _relay_tpl is None:
                                    _relay_tpl = _t
                        if _tpl is None:
                            _tpl = _tpl_inexact
                        if _tpl is None:
                            _tpl = _relay_exact
                    # 2026-12-13 relay acceptance: mesh peers relay every
                    # find (~7.5 submissions/find observed) with their OWN
                    # wallet as the submitter — the old address-strict match
                    # pre-rejected all of them (~10.5k/day), including the
                    # ones that arrive when the finder's own submit crashed.
                    # A matched relay still carries the finder's coinbase in
                    # its merkle, so the block pays the FINDER; the full
                    # validate_block gauntlet below is unchanged (replay of
                    # an already-adopted block loses the fork check).
                    if _tpl is None:
                        _tpl = _relay_tpl
                    try:
                        _n = int(nonce) & 0xFFFFFFFF
                    except Exception:
                        _n = None
                    if len(header_bytes) != 80:
                        _reject = 'missing/short header'
                    elif _tpl is None:
                        _reject = 'unknown template (stale or unserved)'
                    elif _n is None:
                        _reject = 'bad nonce'
                    elif _coordinator_find(_tpl.get('address') or '',
                                          _miners_now, _coord_now):
                        _reject = 'coordinator wallets do not mine'
                        print("⛏ SUBMIT REJECTED: find pays coordinator %s — handed in by %s"
                              % ((_tpl.get('address') or '-')[:16], (miner_addr or '-')[:16]),
                              flush=True)
                    if _reject:
                        _vs = getattr(self.chain, '_verify_stats', None)
                        if _vs is not None:
                            _vs['rejected'] = _vs.get('rejected', 0) + 1
                        print(f"❌ P1 adopt pre-reject: {_reject} | addr {(miner_addr or '-')[:12]} | hdr {header_hex[:40] if header_hex else '-'}...")
                    else:
                        if _tpl.get('address') not in ('', (miner_addr or '')):
                            _vs = getattr(self.chain, '_verify_stats', None)
                            if _vs is not None:
                                _vs['relay_submits'] = _vs.get('relay_submits', 0) + 1
                        from quartz.blockchain import BlockHeader as _BH
                        # Reconstruct the block from the board's SUBMITTED
                        # header — it IS the board's as-mined buffer (C3
                        # boards carry their own timestamp + embedded nonce;
                        # WROOM boards the served form). The txs come from
                        # the cached template: the merkle the board hashed
                        # commits exactly these txs.
                        _hdr_obj = _BH.deserialize(header_bytes)
                        _hdr_obj.nonce = _n & 0xFFFFFFFF
                        # 2026-12-13: work on a COPY — the old code mutated
                        # the cached template's block in place, which was
                        # safe only while every template matched at most one
                        # submit (the finder's). With relay acceptance, the
                        # finder + relays match the SAME entry concurrently.
                        import copy as _copy
                        try:
                            _block = _copy.deepcopy(_tpl['block'])
                        except Exception:
                            _block = _tpl['block']  # legacy shared form
                        _block.header = _hdr_obj
                        # PoW must verify over the board's EXACT as-mined input:
                        # the submitted bytes VERBATIM + the submitted nonce
                        # appended (same reconstruction as the stage-1 verify lane).
                        # Re-serializing embeds the nonce into the header's nonce
                        # field — boards whose mining buffer leaves that field at 0
                        # (classic builds append the nonce without embedding it)
                        # hashed a different 88-byte input, so the re-serialized
                        # form never reproduced their proof (the 13:30-15:10
                        # adoption freeze).
                        _block._p1_raw_header = header_bytes
                        _block._p1_nonce = int(nonce)
                        # v090.2: keyed miners — stash the registered device
                        # key so validate_block's PoW matrix can reproduce the
                        # HMAC-gated hash (keyless variants never match it).
                        _block._p1_device_key = _load_miner_keys().get(miner_addr)
                        _bits_before = self.chain.consensus.current_difficulty
                        # 2026-12-16 equal-race: validate against the SERVED
                        # difficulty (per-miner calibration), not the chain
                        # default. Templates served before this deploy lack
                        # 'target_bits' → None → unchanged behavior.
                        _is_valid, _reject_reason = self.chain.consensus.accept_block(
                            _block,
                            expected_difficulty=_tpl.get('target_bits'))
                        if not _is_valid:
                            print(f"❌ P1 adoption rejected ({miner_addr[:16]}): {_reject_reason}")
                            _vs = getattr(self.chain, '_verify_stats', None)
                            if _vs is not None:
                                _vs['adoption_rejected'] = _vs.get('adoption_rejected', 0) + 1
                            # v2026-12-12: port the poison-tx eviction from the legacy
                            # mine_block path — a template tx that fails consensus at
                            # adopt time must LEAVE the mempool, or every rebuilt
                            # template re-serves it and every submit rejects (stall).
                            # Only tx-index reasons trigger it; PoW/difficulty/
                            # linkage/coinbase rejects keep the mempool untouched.
                            try:
                                import re as _re
                                _m = _re.match(r"tx (\d+)", str(_reject_reason))
                                if _m:
                                    _idx = int(_m.group(1))
                                    _btxs = getattr(_block, 'transactions', None) or []
                                    if 0 < _idx < len(_btxs):
                                        _bad = _btxs[_idx]
                                        _bad_out = {(ph, i2) for ph, i2, _s, _p in _bad.inputs}
                                        _evicted = []
                                        for entry in self.chain.consensus.mempool.list_txs():
                                            if entry.tx.txid == _bad.txid or (entry.spends & _bad_out):
                                                _evicted.append(entry.tx.txid)
                                        for t_txid in _evicted:
                                            self.chain.consensus.mempool.remove(t_txid)
                                        _evict_set = set(_evicted)
                                        self.chain.mempool = [t for t in self.chain.mempool
                                                              if getattr(t, 'txid', None) not in _evict_set]
                                        self.chain.save()
                                        print(f"🧹 Evicted {len(_evicted)} poison tx(s) from mempool — next template skips them")
                            except Exception as _ev_err:
                                print(f"🧹 Poison-tx eviction failed: {_ev_err}")
                        else:
                            # Mirror consensus state into the legacy chain view + persist
                            self.chain.blocks = self.chain.consensus.blocks
                            # 2026-12-27: a relayed find is counted (and compensated) only here, after the
                            # block has passed accept_block. Until today it was recorded before the check,
                            # so relayers were paid 0.84 QZ for finds that were then rejected.
                            if _tpl.get('address') not in ('', (miner_addr or '')):
                                _record_relay_edge(self.chain, _tpl.get('address') or '', miner_addr)
                            self.chain.balances = self.chain.consensus.balances
                            self.chain.current_difficulty = self.chain.consensus.current_difficulty
                            _confirmed = {t.txid for t in _block.transactions}
                            self.chain.mempool = [t for t in self.chain.mempool
                                                  if t.txid not in _confirmed]
                            # Drain the pending-message queue for carriers confirmed in
                            # this block (same drain mine_block does — without it the
                            # carriers would re-attach to every subsequent template).
                            _pending = getattr(self.chain, '_pending_msgs', None)
                            if _pending:
                                try:
                                    with self.chain._save_lock:
                                        _before = len(_pending)
                                        self.chain._pending_msgs = [
                                            m for m in _pending
                                            if _msg_entry_to_tx(m).txid not in _confirmed
                                        ]
                                        if _before != len(self.chain._pending_msgs):
                                            self.chain.save_pending_msgs()
                                            print(f"📨 Messages confirmed: "
                                                  f"{_before - len(self.chain._pending_msgs)} "
                                                  f"(pending: {len(self.chain._pending_msgs)})")
                                except Exception as _drain_err:
                                    print(f"📨 carrier drain error: {_drain_err}")
                            self.chain.save()
                            # Observability (Review 02 rollout step 1+2): log the real
                            # controller decision (bits delta across accept) + the SHADOW
                            # work-rate decision (§03B) side by side. Shadow never
                            # touches consensus.
                            _new_h = len(self.chain.blocks) - 1
                            try:
                                _bits_after = self.chain.consensus.current_difficulty
                                if _bits_before != _bits_after:
                                    _log_adj({'source': 'retarget', 'height': _new_h,
                                              'old_bits': _bits_before,
                                              'new_bits': _bits_after})
                                _sh = _shadow_work_rate(self.chain)
                                if _sh is not None:
                                    _sh.update({'source': 'shadow', 'height': _new_h,
                                                'real_bits': _bits_after})
                                    _log_adj(_sh)
                            except Exception:
                                pass
                            # Equal-race rate measurement (2026-12-16): a
                            # landed solve on a served job measures the
                            # miner's TRUE rate (2^bits / solve-time) —
                            # self-reported hashrate is never used.
                            try:
                                _eq_solve_t = time.time() - _tpl.get(
                                    'served_at', time.time())
                                _eq_addr = (_tpl.get('address')
                                            or (miner_addr or ''))
                                if _eq_addr:
                                    _calib_update_rate(
                                        self.chain,
                                        _eq_addr.encode()[:6].hex(),
                                        _tpl.get('target_bits',
                                                 self.chain.current_difficulty),
                                        _eq_solve_t)
                            except Exception:
                                pass
                            # blocks_found counts ADOPTED wins only (2026-12-12): the
                            # counter used to increment per submit, so the graph's
                            # "blocks" label showed share counts, not real wins.
                            # 2026-12-13: with relay acceptance, credit the win to
                            # the address the matched template PAYS (the finder),
                            # not the relaying board. NOTE: the concurrent
                            # coinbase_wins change (also 2026-12-13) additionally
                            # scans adopted blocks' coinbases, so relay-adopted
                            # wins are chain-truth-attributed automatically there.
                            try:
                                _credit_addr = _tpl.get('address') or (miner_addr or '')
                                _credit_key = (_credit_addr.encode()[:6].hex()
                                               if _credit_addr else key)
                                _st = self.chain.miner_stats.setdefault(_credit_key, {
                                    'address': _credit_addr or (miner_addr or ''),
                                    'hashrate': 0,
                                    'blocks_found': 0, 'last_submit': time.time(),
                                    'first_seen': time.time()})
                                _st['blocks_found'] = _st.get('blocks_found', 0) + 1
                            except Exception:
                                pass
                            # Response captured INSIDE the lock — the values
                            # must describe the post-adopt tip even if another
                            # submit advances the chain before we write.
                            _success = {
                                "status": "adopted",
                                "job_id": job_id,
                                "block_height": _new_h,
                                "reward": get_miner_reward(_new_h) / 1e8,
                            }
                # Responses outside the lock: network writes must never
                # hold _tpl_build_lock (a stalled TCP peer would stall
                # every poll and adoption behind it).
                if _reject:
                    self.json_error(400, f'rejected: {_reject}')
                    return
                if _is_valid is False:
                    self.json_error(400, f'rejected: {_reject_reason}')
                    return
                if _success:
                    # Throttle allowance: only LANDED blocks consume it. Counting attempts
                    # bricked the whole fleet via orphan+retry storms (incident 2026-12-14);
                    # the spec comment above says "accepted blocks" — this restores it.
                    _rl_ok = _rate_limits.setdefault(miner_addr, [])
                    _rl_ok.append(time.time())
                self.json_response(_success)
                return

            # P1 stage 2 RETIRED (2026-12-11 ~13:1x): the mismatch/stale
            # rejections blocked the C3 boards — they embed the found nonce
            # AND refresh the header timestamp in their mining buffer, so
            # their submitted header IS their as-mined proof (the verify lane
            # + the adoption path validate it directly). Every share now
            # triggers production in templates/legacy modes; adopt mode runs
            # its own validation gauntlet below.
            block = self.chain.mine_block(miner_id, f"ESP32-{job_id[:8]}", miner_addr=miner_addr or None)

            self.json_response({
                "status": "accepted",
                "job_id": job_id,
                "block_height": len(self.chain.blocks) - 1,
                "reward": get_miner_reward(len(self.chain.blocks) - 1) / 1e8,
            })

        elif path == '/api/v1/faucet':
            # Testnet faucet v2 (2026-09-02) — wallet-funded, rate-limited,
            # REAL transactions. v1 minted synthetic coins outside blocks,
            # which broke supply accounting; v2 spends from a funded wallet
            # (QUARTZ_FAUCET_WALLET) through the same UTXO/mempool path as
            # /send, so every drip is an ordinary mined-in tx.
            fw_path = os.environ.get('QUARTZ_FAUCET_WALLET', '')
            if not fw_path or not os.path.isfile(fw_path):
                self.json_error(404, 'Faucet not configured - mine a block '
                                     'to earn test QZ (~30s at current difficulty)')
                return
            address = body.get('address', '').strip()
            if not address:
                self.json_error(400, 'Missing address')
                return
            from quartz.crypto import validate_address, sign_message
            if not validate_address(address):
                self.json_error(400, 'Invalid address')
                return

            # Client IP - nginx fronts /api, trust XFF only from loopback
            # v2026-12-27: replaced by _client_ip (same rule as
            # messages/send): CF-Connecting-IP, else X-Real-IP, else peer.
            ip = _client_ip(self)

            ok, wait_s, scope = FAUCET_LIMIT.allow(address, ip)
            if not ok:
                self.json_error(429, f'Faucet rate limit reached ({scope}) - '
                                     f'try again in ~{max(wait_s, 1)}s')
                return

            with open(fw_path) as _f:
                fw = json.load(_f)
            faddr = fw['address']
            fpub = bytes.fromhex(fw['public_key'])
            fpriv = bytes.fromhex(fw['private_key'])

            DRIP_SATS = 10 * 10**8   # 10 test QZ per drip
            FEE = 1000

            with _SEND_LOCK:
                utxo_set = self.chain.consensus.utxo_set
                futxos = sorted(utxo_set.get_utxos_for(faddr.encode()),
                                key=lambda u: u.amount)
                available = sum(u.amount for u in futxos)
                if available < DRIP_SATS + FEE:
                    self.json_error(503, f'Faucet is dry ({available / 1e8:.1f} QZ left) '
                                         '- mine a block instead (~30s)')
                    return
                selected, covered = [], 0
                for u in futxos:
                    selected.append(u)
                    covered += u.amount
                    if covered >= DRIP_SATS + FEE:
                        break
                pending_spends = set()
                for entry in self.chain.consensus.mempool.list_txs():
                    pending_spends |= entry.spends
                if any((u.txid, u.index) in pending_spends for u in selected):
                    self.json_error(429, 'Previous faucet tx still confirming - '
                                         'retry in ~30s')
                    return
                change = covered - DRIP_SATS - FEE
                msg = f"{faddr}{address}{DRIP_SATS}".encode()
                sig = sign_message(fpriv, msg)
                outputs = [(DRIP_SATS, address.encode())]
                if change > 0:
                    outputs.append((change, faddr.encode()))
                tx = Transaction(
                    version=1,
                    inputs=[(u.txid, u.index, sig, fpub) for u in selected],
                    outputs=outputs,
                    data=b'faucet',
                )

                # v2026-12-12: same adaptive fee floor as /send — 1 sat/byte
                # of the serialized tx; multi-input faucet txs from a
                # fragmented wallet exceed the flat 1000. The faucet's own
                # sig covers faddr||to||drip only, so the fee can rise out
                # of change freely.
                for _ in range(6):
                    _need = MIN_RELAY_FEE * len(tx.serialize()) + 50
                    if _need <= FEE:
                        break
                    FEE = _need
                    # Same top-up-only-if-needed guard as /send — the
                    # append-then-check pattern burned one UTXO per pass.
                    if covered < DRIP_SATS + FEE:
                        _picked = {(u.txid, u.index) for u in selected}
                        _rest = sorted(
                            (u for u in futxos
                             if (u.txid, u.index) not in _picked),
                            key=lambda u: u.amount, reverse=True)
                        for u in _rest:
                            selected.append(u)
                            covered += u.amount
                            if covered >= DRIP_SATS + FEE:
                                break
                        if covered < DRIP_SATS + FEE:
                            self.json_error(503, 'Faucet UTXOs too fragmented '
                                                 'for the min relay fee — needs top-up')
                            return
                    change = covered - DRIP_SATS - FEE
                    outputs = [(DRIP_SATS, address.encode())]
                    if change > 0:
                        outputs.append((change, faddr.encode()))
                    tx = Transaction(
                        version=1,
                        inputs=[(u.txid, u.index, sig, fpub) for u in selected],
                        outputs=outputs,
                        data=b'faucet',
                    )

                # Hard invariant: never broadcast an under-fee faucet tx.
                if MIN_RELAY_FEE * len(tx.serialize()) > FEE:
                    self.json_error(400, f"fee floor convergence failed "
                                         f"(size {len(tx.serialize())}, fee {FEE})")
                    return

                ok_add, reason = self.chain.consensus.mempool.add(tx, utxo_set)
                if not ok_add:
                    self.json_error(429, f'Faucet tx not accepted ({reason}) - '
                                         'retry in ~30s')
                    return
                self.chain.mempool.append(tx)
                self.chain.save()
                FAUCET_LIMIT.commit(address, ip)
                print(f"FAUCET drip: 10 QZ -> {address[:12]}... "
                      f"(txid {tx.txid.hex()[:16]}, ip {ip}, "
                      f"{(available - DRIP_SATS) / 1e8:.1f} QZ left)")
            self.json_response({"status": "sent", "amount": "10 QZ",
                                "address": address, "txid": tx.txid.hex()[:16],
                                "confirm_seconds": 30})

        elif path == '/api/v1/auth/verify':
            # Login-with-Quartz step 2: verify wallet-signed challenge.
            # Proves control of the address's private key — signature must
            # verify, derived address must match, nonce must be fresh & unused.
            address = body.get('address', '')
            challenge = body.get('challenge', '')
            sig_hex = body.get('signature', '')
            pk_hex = body.get('public_key', '')
            if not all((address, challenge, sig_hex, pk_hex)):
                self.json_error(400, 'Missing address/challenge/signature/public_key')
                return
            # local import: the /send branch below re-imports these names
            # locally, shadowing module-level bindings for the whole
            # function scope (UnboundLocalError otherwise)
            from quartz.crypto import (verify_signature, validate_address,
                                       public_key_to_address as pk_to_addr)
            if not hasattr(self.chain, '_auth_challenges'):
                self.chain._auth_challenges = {}
            issued = self.chain._auth_challenges.get(challenge)
            if issued is None or time.time() - issued > 300:
                self.json_error(401, 'Unknown or expired challenge')
                return
            del self.chain._auth_challenges[challenge]  # single-use
            try:
                pub = bytes.fromhex(pk_hex)
                sig = bytes.fromhex(sig_hex)
            except ValueError:
                self.json_error(400, 'Bad hex in public_key/signature')
                return
            if not validate_address(address):
                self.json_error(400, 'Invalid address format')
                return
            if pk_to_addr(pub) != address:
                self.json_error(401, 'Public key does not match address')
                return
            if not verify_signature(pub, challenge.encode(), sig):
                self.json_error(401, 'Invalid signature')
                return
            self.json_response({"valid": True, "address": address,
                                "logged_in_at": int(time.time())})

        elif path == '/api/v1/send':
            # Broadcast a signed transaction
            # Body: { "from": "Qk...", "to": "Qk...", "amount": 1.5, "signature": "hex", "public_key": "hex" }
            from_addr = body.get('from', '')
            to_addr = body.get('to', '')
            amount_qz = float(body.get('amount', 0))
            signature_hex = body.get('signature', '')
            public_key_hex = body.get('public_key', '')
            message_hex = body.get('message', '')  # pre-serialized tx message that was signed

            if not from_addr or not to_addr or amount_qz <= 0:
                self.json_error(400, "Missing from/to/amount")
                return
            if not signature_hex or not public_key_hex:
                self.json_error(400, "Missing signature or public_key")
                return

            amount_sats = int(amount_qz * 1e8)

            # Check sender has enough balance
            sender_balance = self.chain.balances.get(from_addr, 0)
            if sender_balance < amount_sats:
                self.json_error(400, f"Insufficient balance: {sender_balance / 1e8} QZ < {amount_qz} QZ")
                return

            # Verify the signature
            try:
                from quartz.crypto import verify_signature, validate_address, public_key_to_address
                pub_key = bytes.fromhex(public_key_hex)
                sig = bytes.fromhex(signature_hex)
                
                # Verify the public key matches the sender address
                derived_addr = public_key_to_address(pub_key)
                if derived_addr != from_addr:
                    self.json_error(400, "Public key does not match sender address")
                    return
                
                # v2026-12-18: the signed message MUST bind from||to||amount —
                # block validation reconstructs exactly this from the tx
                # contents, so a client-supplied message that differs would
                # pass intake but never confirm. Firmware posts its message;
                # it must match the reconstruction.
                msg = f"{from_addr}{to_addr}{amount_sats}".encode()
                if message_hex and bytes.fromhex(message_hex) != msg:
                    self.json_error(400, "message does not match from/to/amount")
                    return

                if not verify_signature(pub_key, msg, sig):
                    self.json_error(400, "Invalid signature")
                    return
            except Exception as e:
                self.json_error(400, f"Signature verification failed: {e}")
                return

            # 2026-08-31: serialize build+submit — concurrent /send calls
            # (ThreadingHTTPServer) raced UTXO selection and could mint
            # conflicting transactions.
            with _SEND_LOCK:
                # Build a real UTXO-spending transaction.
                # The signature above authorizes the spend; the inputs reference
                # UTXOs locked to this address, and outputs pay the recipient
                # (plus change back to the sender).
                utxo_set = self.chain.consensus.utxo_set
                # v2026-12-12: LARGEST-first — minimizes the input count
                # (smaller tx → lower fee, stays under the min-relay and
                # max-size floors). Smallest-first grabbed dust first and
                # bloated multi-input txs.
                sender_utxos = sorted(
                    utxo_set.get_utxos_for(from_addr.encode()),
                    key=lambda u: u.amount, reverse=True,
                )
                # Covenant: locked outputs (founder-mined coins, immature
                # coinbases) are unspendable — never select them. Spendable
                # means valid in the next block (lock_until <= tip + 1).
                _tip = len(self.chain.blocks) - 1
                sender_utxos = [u for u in sender_utxos
                                if not u.lock_until or u.lock_until <= _tip + 1]

                # Legacy-balance mint path REMOVED 2026-12-11 (testnet reset):
                # the fresh ledger is consensus-committed data only —
                # balances and UTXOs derive from blocks, no off-chain minting.
                # A send with insufficient real UTXOs is rejected below.
                available = sum(u.amount for u in sender_utxos)

                # v2026-09-02 fee fix: a UTXO exactly equal to the price
                # (e.g. change from a prior 1 QZ payment) left change<=0,
                # fee collapsed to 0 -> mempool min-relay reject. Select
                # enough to always cover amount + fee.
                FEE_SATS = 1000
                if available < amount_sats + FEE_SATS:
                    self.json_error(400, f"Insufficient UTXOs: {available / 1e8} QZ < {amount_qz} QZ + fee")
                    return

                # Select UTXOs (largest first) until amount + fee is covered
                selected, covered = [], 0
                for u in sender_utxos:
                    selected.append(u)
                    covered += u.amount
                    if covered >= amount_sats + FEE_SATS:
                        break

                # v2026-09-02: wallets with stale UTXO state re-send a NEW tx
                # spending the same outpoint while the first is still pending.
                # mempool.add() catches some of these, but the eviction loop
                # (block template with conflicting pair → whole-block reject →
                # evict-one) kept resurrecting them — every retry returned 200
                # while nothing ever confirmed (10 dead sends, 2026-09-02
                # 03:44–03:56). Refuse the conflict up front, at selection.
                pending_spends = set()
                for entry in self.chain.consensus.mempool.list_txs():
                    pending_spends |= entry.spends
                if any((u.txid, u.index) in pending_spends for u in selected):
                    self.json_error(409, "Previous payment is still confirming — "
                                         "wait ~30 s for the next block, then try again")
                    return

                change = covered - amount_sats - FEE_SATS  # fee: 1000 sats (> min relay for ~222-byte tx)
                outputs = [(amount_sats, to_addr.encode())]
                if change > 0:
                    outputs.append((change, from_addr.encode()))

                tx = Transaction(
                    version=1,
                    inputs=[(u.txid, u.index, sig, pub_key) for u in selected],
                    outputs=outputs,
                )

                # v2026-12-12: fee floor = 1 sat/byte of the SERIALIZED tx
                # (MIN_RELAY_FEE). The flat 1000 rejected multi-input txs
                # from fragmented wallets (12-input tx = 1641 bytes →
                # 1000 < 1641 → min-relay reject). The fee is NOT part of
                # the signed client message (sig covers from||to||amount
                # only), so the server may raise it out of change without
                # breaking signature verification. Measure the built tx,
                # top up UTXOs if the higher fee needs them, rebuild.
                for _ in range(6):
                    _need = MIN_RELAY_FEE * len(tx.serialize()) + 50
                    if _need <= FEE_SATS:
                        break
                    FEE_SATS = _need
                    # Top up ONLY if the raised fee outgrew covered — the
                    # naive append-then-check burned one UTXO per iteration
                    # even when covered already satisfied the threshold
                    # (v1 spiral: fee chased size, always 79 sats short).
                    if covered < amount_sats + FEE_SATS:
                        _picked = {(u.txid, u.index) for u in selected}
                        _rest = sorted(
                            (u for u in sender_utxos
                             if (u.txid, u.index) not in _picked),
                            key=lambda u: u.amount, reverse=True)
                        for u in _rest:
                            selected.append(u)
                            covered += u.amount
                            if covered >= amount_sats + FEE_SATS:
                                break
                        if covered < amount_sats + FEE_SATS:
                            self.json_error(400, f"Insufficient UTXOs: "
                                                 f"{covered / 1e8} QZ < {amount_qz} QZ "
                                                 f"+ {_need} sat fee (tx size)")
                            return
                        if any((u.txid, u.index) in pending_spends for u in selected):
                            self.json_error(409, "Previous payment is still confirming — "
                                                 "wait ~30 s for the next block, then try again")
                            return
                    change = covered - amount_sats - FEE_SATS
                    outputs = [(amount_sats, to_addr.encode())]
                    if change > 0:
                        outputs.append((change, from_addr.encode()))
                    tx = Transaction(
                        version=1,
                        inputs=[(u.txid, u.index, sig, pub_key) for u in selected],
                        outputs=outputs,
                    )

                # Hard invariant: never submit an under-fee tx — if the
                # rebuild spiral still undershoots (pathological dust),
                # fail loudly with the real numbers instead of letting the
                # mempool reject a doomed tx.
                _final_size = len(tx.serialize())
                if MIN_RELAY_FEE * _final_size > FEE_SATS:
                    self.json_error(400, f"fee floor convergence failed: "
                                         f"size {_final_size} needs "
                                         f"{MIN_RELAY_FEE * _final_size} sats, "
                                         f"fee {FEE_SATS}")
                    return

                # Submit to the consensus mempool — mined in the next block
                ok, mempool_reason = self.chain.consensus.mempool.add(tx, utxo_set)
                if not ok:
                    if 'double-spend' in str(mempool_reason).lower():
                        self.json_error(409, "Previous payment is still confirming — wait ~30 s and try again")
                    else:
                        self.json_error(400, f"Transaction rejected: {mempool_reason}")
                    return

                # Also track in legacy mempool for restart persistence
                self.chain.mempool.append(tx)

                # Save state
                self.chain.save()

            self.json_response({
                "status": "sent",
                "txid": tx.txid.hex()[:16],
                "from": from_addr,
                "to": to_addr,
                "amount_qz": amount_qz,
                "est_confirm_seconds": 30,
            })

        elif path == '/api/v1/mine':
            # Manual mine trigger (demo)
            miner_idx = int(body.get('miner', 0)) if 'body' in dir() else 0
            miner = DEMO_MINERS[miner_idx % len(DEMO_MINERS)]
            block = self.chain.mine_block(miner['id'], miner['name'])
            self.json_response({"status": "mined", "height": len(self.chain.blocks) - 1})

        elif path == '/api/v1/agent/decide':
            # LLM-backed agent decision endpoint
            # ESP32 POSTs its state, node proxies to LLM, returns action
            self.handle_agent_decide(body)

        elif path == '/api/v1/inference/request':
            self.handle_inference_request(body)

        elif path == '/api/v1/inference/submit':
            self.handle_inference_submit(body)

        elif path == '/api/v1/inference/register':
            self.handle_inference_register(body)


        else:
            self.json_error(404, "Not found")

    def handle_agent_decide(self, body):
        # 2026-12-27: REMOVED. This handler forwarded caller-written text
        # to an LLM endpoint, with the operator's key from the environment,
        # to anyone who could reach it — no authentication. The endpoint is
        # gone: answer 410 and do nothing else (no prompt is built, no
        # environment variable is read, no outbound request is made).
        self.json_error(410, "agent/decide has been removed")

    def json_response(self, data, code=200):
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Access-Control-Allow-Origin', '*')
        self.end_headers()
        self.wfile.write(json.dumps(data, indent=2).encode())

    def json_error(self, code, message):
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Access-Control-Allow-Origin', '*')
        self.end_headers()
        self.wfile.write(json.dumps({"error": message}, indent=2).encode())

    def do_OPTIONS(self):
        # CORS preflight — allow all origins, methods, headers
        self.send_response(204)
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type')
        self.send_header('Access-Control-Max-Age', '86400')
        self.end_headers()

    # ------------------------------------------------------------------
    # OTA firmware distribution (2026-12-13, signed-manifest OTA).
    #
    # Every node serves its OWN copies of the signed manifest + firmware
    # bins from DATA_DIR/ota/ — LAN farms keep working airgapped, no CDN
    # dependency. Files are produced and signed by tools/ota-release.py
    # and served VERBATIM (never generated at serve time): the bytes a
    # board downloads are exactly the bytes the release key signed.
    # NOTE: deliberately NOT in RELAY_PREFIXES — each node serves its own
    # copies; forwarding OTA traffic upstream would defeat that.
    # ------------------------------------------------------------------
    _OTA_BIN_ALLOWED = set(
        'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-')

    def _ota_serve_manifest(self):
        p = os.path.join(DATA_DIR, 'ota', 'manifest.json')
        try:
            with open(p, 'rb') as f:
                data = f.read()
        except OSError:
            self.json_error(404, "No OTA manifest published on this node")
            return
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _ota_serve_bin(self, fname):
        # Strict name allowlist — the release tool controls bin names, so
        # anything that even smells like traversal is rejected outright.
        if (not fname or fname in ('.', '..') or '/' in fname or '\\' in fname
                or len(fname) > 64
                or not all(c in self._OTA_BIN_ALLOWED for c in fname)):
            self.json_error(400, "Bad OTA bin name")
            return
        p = os.path.join(DATA_DIR, 'ota', fname)
        try:
            with open(p, 'rb') as f:
                data = f.read()
        except OSError:
            self.json_error(404, "OTA bin not found")
            return
        self.send_response(200)
        self.send_header('Content-Type', 'application/octet-stream')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format, *args):
        pass  # suppress default logging

    # ── Inference Marketplace ──────────────────────────────────
    # State: pending requests + completed results
    # In production this would be in the chain or a DB; here it's in-memory.
    INFERENCE_PRICE_QZ = 1  # 1 QZ per inference
    INFERENCE_PRICE_SATS = INFERENCE_PRICE_QZ * 100_000_000
    INFERENCE_PENDING = {}   # request_id → {input, payer, status, ...}
    INFERENCE_RESULTS = {}   # request_id → {prediction, attestation, ...}
    INFERENCE_COUNTER = [0]
    INFERENCE_PAYTO = os.environ.get('QUARTZ_INFERENCE_PAYTO', '').strip()

    # Registered inference nodes (ESP32 boards running ml-demo firmware)
    # In production: boards register on-chain with their PUF fingerprint
    INFERENCE_NODES = {}     # node_id → {address, last_seen, model_hash}

    # Dev wallet pays the inference node from its own balance for demo purposes
    # (in production, the payer's QZ is escrowed and released to the node)


    def handle_inference_request(self, body):
        """POST /api/v1/inference/request
        Client pays QZ (deducted from balance), gets a request_id.
        Node forwards to a registered ESP32 inference node.
        """
        payer_addr = body.get('payer', '')
        input_hex = body.get('input', '')  # 784 bytes hex-encoded

        if not payer_addr or not input_hex:
            self.json_error(400, "Missing payer or input")
            return

        # Verify payment: check payer has enough balance
        bal = self.chain.balances.get(payer_addr, 0)
        if bal < self.INFERENCE_PRICE_SATS:
            self.json_error(402, f"Insufficient balance: {bal/1e8} QZ, need {self.INFERENCE_PRICE_QZ} QZ")
            return

        # Deduct payment (escrow — held until inference completes)
        self.chain.balances[payer_addr] = bal - self.INFERENCE_PRICE_SATS

        # Generate request ID
        self.INFERENCE_COUNTER[0] += 1
        req_id = f"inf_{self.INFERENCE_COUNTER[0]:06d}"

        self.INFERENCE_PENDING[req_id] = {
            'payer': payer_addr,
            'input': input_hex,
            'status': 'queued',
            'created': time.time(),
            'price_qz': self.INFERENCE_PRICE_QZ,
        }

        # If we have a registered inference node, mark as dispatched
        if self.INFERENCE_NODES:
            node_id = list(self.INFERENCE_NODES.keys())[0]
            self.INFERENCE_PENDING[req_id]['status'] = 'dispatched'
            self.INFERENCE_PENDING[req_id]['node'] = node_id
        else:
            # No hardware node — simulate inference (demo mode)
            self.INFERENCE_PENDING[req_id]['status'] = 'simulating'

        self.json_response({
            'request_id': req_id,
            'status': self.INFERENCE_PENDING[req_id]['status'],
            'price_qz': self.INFERENCE_PRICE_QZ,
            'payer_balance_qz': self.chain.balances[payer_addr] / 1e8,
            'message': 'Poll /api/v1/inference/result/' + req_id + ' for result',
        })


    def handle_inference_result(self, req_id):
        """GET /api/v1/inference/result/{req_id}
        Returns the inference result + attestation if ready.
        ESP32 inference nodes POST their results here (see below).
        """
        if req_id in self.INFERENCE_RESULTS:
            r = self.INFERENCE_RESULTS[req_id]
            self.json_response({
                'request_id': req_id,
                'status': 'completed',
                'prediction': r['prediction'],
                'logits': r['logits'],
                'input_hash': r['input_hash'],
                'output_hash': r['output_hash'],
                'model_hash': r['model_hash'],
                'attestation': r['attestation'],
                'node_id': r.get('node_id', 'unknown'),
                'verified': True,
                'note': 'PUF attestation verifies this inference ran on physical ESP32 hardware',
            })
        elif req_id in self.INFERENCE_PENDING:
            p = self.INFERENCE_PENDING[req_id]
            # Simulate completion after 3 seconds (demo mode, no hardware node)
            if p['status'] == 'simulating' and (time.time() - p['created']) > 3:
                import hashlib as _hl
                input_bytes = bytes.fromhex(p['input']) if p['input'] else b'\x00' * 784
                input_hash = _hl.sha256(input_bytes).hexdigest()
                # Simulated prediction (placeholder — real HW returns actual inference)
                fake_logits = [0] * 10
                fake_logits[7] = 42  # "prediction 7"
                output_bytes = b''.join(l.to_bytes(4, 'little', signed=True) for l in fake_logits)
                output_hash = _hl.sha256(output_bytes).hexdigest()
                model_hash = _hl.sha256(b'placeholder-model-weights').hexdigest()
                attestation = _hl.sha256(
                    b'demo-puf-key' + bytes.fromhex(input_hash) +
                    bytes.fromhex(output_hash) + bytes.fromhex(model_hash)
                ).hexdigest()
                self.INFERENCE_RESULTS[req_id] = {
                    'prediction': 7,
                    'logits': fake_logits,
                    'input_hash': input_hash,
                    'output_hash': output_hash,
                    'model_hash': model_hash,
                    'attestation': attestation,
                    'node_id': 'simulated',
                }
                # Payment routing (2026-12-22, Norman): recipient is
                # configurable — QUARTZ_INFERENCE_PAYTO wins when set;
                # otherwise the dev wallet remains the demo fallback.
                payto = self.INFERENCE_PAYTO
                if not payto and self.chain.dev_wallet:
                    payto = self.chain.dev_wallet['address']
                if payto:
                    self.chain.balances[payto] = self.chain.balances.get(payto, 0) + self.INFERENCE_PRICE_SATS
                del self.INFERENCE_PENDING[req_id]
                self.json_response({
                    'request_id': req_id,
                    'status': 'completed',
                    'prediction': 7,
                    'logits': fake_logits,
                    'input_hash': input_hash,
                    'output_hash': output_hash,
                    'model_hash': model_hash,
                    'attestation': attestation,
                    'node_id': 'simulated',
                    'verified': False,
                    'note': 'Simulated inference (no hardware node registered). Flash ml-demo firmware and register for real attestation.',
                })
            else:
                self.json_response({
                    'request_id': req_id,
                    'status': p['status'],
                    'message': 'Inference in progress, poll again...',
                })
        else:
            self.json_error(404, "Unknown request_id")


    def handle_inference_submit(self, body):
        """POST /api/v1/inference/submit  (called by ESP32 inference node)
        ESP32 posts its result + attestation. Node credits the inference node.
        """
        req_id = body.get('request_id', '')
        if req_id not in self.INFERENCE_PENDING:
            self.json_error(404, "Unknown request_id")
            return

        p = self.INFERENCE_PENDING[req_id]
        node_addr = body.get('node_address', '')
        prediction = body.get('prediction', -1)
        logits = body.get('logits', [])
        input_hash = body.get('input_hash', '')
        output_hash = body.get('output_hash', '')
        model_hash = body.get('model_hash', '')
        attestation = body.get('attestation', '')

        self.INFERENCE_RESULTS[req_id] = {
            'prediction': prediction,
            'logits': logits,
            'input_hash': input_hash,
            'output_hash': output_hash,
            'model_hash': model_hash,
            'attestation': attestation,
            'node_id': body.get('node_id', ''),
            'node_address': node_addr,
        }

        # Credit inference node
        payto = self.INFERENCE_PAYTO or node_addr
        if payto:
            self.chain.balances[payto] = self.chain.balances.get(payto, 0) + self.INFERENCE_PRICE_SATS

        del self.INFERENCE_PENDING[req_id]
        self.json_response({'status': 'accepted', 'request_id': req_id})


    def handle_inference_register(self, body):
        """POST /api/v1/inference/register  (called by ESP32 at boot)
        Registers an ESP32 as an inference node with its PUF fingerprint.
        """
        node_id = body.get('node_id', '')
        node_addr = body.get('node_address', '')
        model_hash = body.get('model_hash', '')

        if not node_id:
            self.json_error(400, "Missing node_id")
            return

        self.INFERENCE_NODES[node_id] = {
            'address': node_addr,
            'model_hash': model_hash,
            'last_seen': time.time(),
        }
        self.json_response({'status': 'registered', 'node_id': node_id, 'nodes': len(self.INFERENCE_NODES)})


    def handle_inference_models(self):
        """GET /api/v1/inference/models — list available models + nodes"""
        self.json_response({
            'models': [{
                'id': 'mnist-demo',
                'name': 'MNIST Digit Classifier (int8)',
                'input_size': 784,
                'output_size': 10,
                'price_qz': self.INFERENCE_PRICE_QZ,
                'description': '28x28 digit classification, 2-layer int8 NN. Hardware-attested via PUF.',
            }],
            'nodes': [
                {'node_id': nid, 'address': n['address'], 'last_seen': n['last_seen']}
                for nid, n in self.INFERENCE_NODES.items()
            ],
            'price_qz': self.INFERENCE_PRICE_QZ,
        })



def mining_simulator(chain):
    """Background thread that simulates ESP32 miners finding blocks."""
    miner_idx = 0
    while True:
        time.sleep(TESTNET_BLOCK_TIME)  # 120 seconds
        try:
            miner = DEMO_MINERS[miner_idx % len(DEMO_MINERS)]
            chain.mine_block(miner['id'], miner['name'])
            miner_idx += 1
        except Exception as e:
            print(f"Mining error: {e}")


def _http_get(url, timeout=30):
    """GET with transparent gzip support. Returns raw (decompressed) bytes."""
    import urllib.request
    import gzip as _gzip
    req = urllib.request.Request(url, headers={
        'Accept-Encoding': 'gzip',
        # Identifiable UA — some CDNs (Cloudflare Bot Fight Mode) 403
        # default python-urllib signatures with error 1010.
        'User-Agent': 'QuartzNode/1.0 (+https://quartzchain.net)',
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        if r.headers.get('Content-Encoding', '').lower() == 'gzip':
            raw = _gzip.decompress(raw)
        return raw


def _resolve_peers():
    """Peer list for sync: QUARTZ_PEERS (comma-separated, p2p) wins over the
    legacy single QUARTZ_SYNC_URL."""
    peers = os.environ.get('QUARTZ_PEERS', '')
    if peers:
        return [p.strip().rstrip('/') for p in peers.split(',') if p.strip()]
    sync = os.environ.get('QUARTZ_SYNC_URL', '').rstrip('/')
    return [sync] if sync else []


def pick_best_peer(peer_infos):
    """Select the sync peer by reported cumulative chainwork, height as
    the tiebreak/fallback (Review 04 P0-2, 2026-12-16). Peer-reported work
    is a discovery hint only — fork resolution stays local to the
    consensus engine. Peers that don't report chainwork (old nodes) fall
    back to height. Returns (peer, height, best_hash, genesis_hash) for
    the winner, or (None, -1, '', '') when no peer answered."""
    best_peer, best_key, best_hash, best_genesis = None, (-1, -1), '', ''
    for p, info in peer_infos:
        try:
            h = int(info.get('height', 0))
        except Exception:
            h = 0
        try:
            w = int(info.get('chainwork', 0) or 0)
        except Exception:
            w = 0
        key = (w, h)
        if key > best_key:
            best_peer, best_key = p, key
            best_hash = info.get('best_hash', '')
            best_genesis = info.get('genesis_hash', '')
    if best_peer is None:
        return (None, -1, '', '')
    return (best_peer, best_key[1], best_hash, best_genesis)


def _snapshot_resync(peer, local_height):
    """Full snapshot pull from peer (bootstrap / deep divergence).
    Returns new height if swapped in, else None."""
    raw = _http_get(peer + '/api/v1/snapshot', timeout=300)
    data = json.loads(raw)  # validate fully before touching disk
    blocks = data.get('blocks')
    if not (isinstance(blocks, list) and len(blocks) > local_height):
        return None
    if getattr(QuartzAPIHandler.chain, '_storage_mode', 'json') == 'sqlite':
        # sqlite lane: import into a fresh temp DB, then swap files
        # atomically and hot-swap the chain. The live DB is untouched
        # until the import has fully succeeded — a failed resync is a
        # no-op (json lane archives + restores the file for the same
        # guarantee).
        _old_chain = QuartzAPIHandler.chain
        db_path = _old_chain._db_path
        tmp_db = db_path + '.sync'
        for _suffix in ('', '-wal', '-shm'):
            try:
                os.remove(tmp_db + _suffix)
            except OSError:
                pass
        _tmp_store = SQLiteChainStore(tmp_db)
        try:
            _tmp_store.import_snapshot(data)
            _tmp_store.checkpoint()
        finally:
            _tmp_store.close()
        _old_chain._store.close()
        for _suffix in ('-wal', '-shm'):
            try:
                os.remove(db_path + _suffix)
            except OSError:
                pass
        os.replace(tmp_db, db_path)  # atomic swap: chain.db is never partial
        new_chain = QuartzChain()  # rebuild state from the new db
        if len(new_chain.blocks) <= local_height:
            return None
        # 2026-12-13: carry the LIVE runtime stats across the swap — a
        # resync rebuilds the chain from the peer snapshot, but the boards
        # still poll THIS node; their miner_stats/relay_edges are runtime
        # state, not chain data, and dropping them made gateway beacons
        # claim an empty fleet after every resync (silent — this path had
        # no logging at all).
        new_chain.miner_stats = getattr(_old_chain, 'miner_stats', {})
        new_chain.relay_edges = getattr(_old_chain, 'relay_edges', {})
        new_chain.coinbase_wins = getattr(_old_chain, 'coinbase_wins', {})
        print(f"🔄 snapshot resync: {local_height} → {len(new_chain.blocks)} blocks from {peer} "
              f"(chain rebuilt — live stats carried: {len(new_chain.miner_stats)} miners, "
              f"{len(new_chain.relay_edges)} mesh edges)", flush=True)
        QuartzAPIHandler.chain = new_chain  # hot-swap
        return len(new_chain.blocks)
    tmp = CHAIN_FILE + '.sync'
    with open(tmp, 'wb') as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, CHAIN_FILE)  # atomic
    new_chain = QuartzChain()  # rebuild state from disk
    if len(new_chain.blocks) <= local_height:
        return None
    # 2026-12-13: carry live runtime stats across the swap (see sqlite lane).
    new_chain.miner_stats = getattr(_old_chain, 'miner_stats', {})
    new_chain.relay_edges = getattr(_old_chain, 'relay_edges', {})
    new_chain.coinbase_wins = getattr(_old_chain, 'coinbase_wins', {})
    print(f"🔄 snapshot resync: {local_height} → {len(new_chain.blocks)} blocks from {peer} "
          f"(live stats carried: {len(new_chain.miner_stats)} miners)", flush=True)
    QuartzAPIHandler.chain = new_chain  # hot-swap
    return len(new_chain.blocks)


def _incremental_sync(peer, chain, interval):
    """Catch up to peer via /blocks/since batches (KBs, not a 31 MB pull).
    Applies foreign blocks through full consensus validation and adopts the
    peer's authoritative small state at tip. Returns (start_h, end_h, err)."""
    start_h = len(chain.blocks)
    while True:
        resp = json.loads(_http_get(
            peer + f'/api/v1/blocks/since/{len(chain.blocks)}',
            timeout=60).decode())
        got = resp.get('blocks') or []
        if not got:
            return start_h, len(chain.blocks), None  # at tip, nothing to do
        applied, err = chain.apply_peer_blocks(got, resp.get('state'))
        if err:
            return start_h, len(chain.blocks), err
        if len(chain.blocks) >= resp.get('tip_height', 0) + 1:
            return start_h, len(chain.blocks), None  # reached peer tip


def standby_sync():
    """Continuous multi-peer chain sync for standby/gateway nodes.

    QUARTZ_PEERS (comma-separated) defines the peer set; every peer is
    polled, and the node syncs incrementally (block batches + tiny state
    payloads) from whichever peer is furthest ahead. The 31 MB snapshot is
    only pulled for bootstrap (>200 blocks behind) or when incremental
    application fails against an ahead peer (deep divergence).

    Fork policy: peers at our height with a different tip hash are ignored
    (first-seen stickiness; growth decides), and we only ever follow peers
    strictly ahead — so a single strange peer cannot flip-flop our chain.
    """
    peers = _resolve_peers()
    interval = int(os.environ.get('QUARTZ_SYNC_INTERVAL', '30'))
    if not peers:
        return
    print(f"🤝 P2P sync peers: {', '.join(peers)}", flush=True)

    while True:
        try:
            # 2026-12-16 (Review 04 P0-2): peer selection by reported
            # cumulative chainwork — height alone can favor a longer
            # low-work chain. Peer-reported work is a discovery hint only;
            # fork resolution stays local to the consensus engine. Peers
            # that don't report chainwork fall back to height.
            infos = []
            for p in peers:
                try:
                    info = json.loads(_http_get(p + '/api/v1/info', timeout=15).decode())
                    infos.append((p, info))
                except Exception as e:
                    print(f"⚠️ peer {p}: {type(e).__name__} (skipping this poll)",
                          flush=True)
            best_peer, best_height, best_hash, best_genesis = pick_best_peer(infos)
            chain = QuartzAPIHandler.chain
            _load_miner_keys()  # v090.2: refresh DEVICE_KEYS for keyed-block sync
            local_height = len(chain.blocks)

            # Genesis identity guard (Bitcoin-style fork follow): if the
            # peer runs a DIFFERENT chain — e.g. the testnet was reset with
            # a new genesis — archive our stale chain and pull the peer's
            # snapshot from scratch. Peers on the same genesis are unaffected.
            our_genesis = chain.blocks[0].header.hash.hex() if chain.blocks else None
            if best_genesis and our_genesis and best_genesis != our_genesis:
                if getattr(chain, '_storage_mode', 'json') == 'sqlite':
                    # sqlite lane: the snapshot import replaces chain.db in
                    # place (no pre-move needed — a failed resync leaves the
                    # live db untouched). A checkpoint-copy of the stale db
                    # is kept for forensics.
                    import shutil as _shutil
                    try:
                        chain._store.checkpoint()
                        _stale = chain._db_path + f'.stale-{int(time.time())}'
                        _shutil.copyfile(chain._db_path, _stale)
                        end = _snapshot_resync(best_peer, 0)
                        if not end:
                            raise RuntimeError("snapshot not ahead after wipe")
                        print(f"🌐 Genesis mismatch — followed reset chain "
                              f"(old db archived as {os.path.basename(_stale)}): "
                              f"0 → {end} from {best_peer}", flush=True)
                        time.sleep(interval)
                        continue
                    except Exception as e:
                        print(f"⚠️ genesis follow failed ({type(e).__name__}: {e}) — "
                              f"keeping local chain, retrying next poll", flush=True)
                        time.sleep(interval)
                        continue
                stale = CHAIN_FILE + f'.stale-{int(time.time())}'
                try:
                    os.replace(CHAIN_FILE, stale)
                    end = _snapshot_resync(best_peer, 0)
                    if not end:
                        raise RuntimeError("snapshot not ahead after wipe")
                    print(f"🌐 Genesis mismatch — followed reset chain "
                          f"(old chain archived as {os.path.basename(stale)}): "
                          f"0 → {end} from {best_peer}", flush=True)
                    time.sleep(interval)
                    continue
                except Exception as e:
                    # Never serve nothing: restore the archived chain and
                    # retry on the next poll.
                    try:
                        if os.path.exists(CHAIN_FILE):
                            os.remove(CHAIN_FILE)
                        if os.path.exists(stale):
                            os.replace(stale, CHAIN_FILE)
                    except OSError:
                        pass
                    print(f"⚠️ genesis follow failed ({type(e).__name__}: {e}) — "
                          f"keeping local chain, retrying next poll", flush=True)
                    time.sleep(interval)
                    continue

            if best_peer is None:
                raise RuntimeError("no peer reachable")

            lag = best_height - local_height
            if lag <= 0:
                time.sleep(interval)
                continue

            if lag > 200:
                end = _snapshot_resync(best_peer, local_height)
                if end:
                    print(f"🔄 Snapshot bootstrap: {local_height} → {end} "
                          f"from {best_peer}", flush=True)
                else:
                    print("⚠️ sync: snapshot not ahead, keeping local chain",
                          flush=True)
            else:
                start, end, err = _incremental_sync(best_peer, chain, interval)
                if err:
                    print(f"⚠️ incremental sync failed: {err}", flush=True)
                    if best_height > len(chain.blocks):
                        end = _snapshot_resync(best_peer, len(chain.blocks))
                        if end:
                            print(f"🔄 Resynced via snapshot: {start} → {end} "
                                  f"from {best_peer}", flush=True)
                elif end > start:
                    print(f"🔄 Synced +{end - start} blocks: {start} → {end} "
                          f"from {best_peer}", flush=True)
        except Exception as e:
            # Transient network errors: log and retry next interval.
            # Standby node keeps serving its last good state meanwhile.
            print(f"⚠️ sync: {type(e).__name__}: {e} (retrying in {interval}s)",
                  flush=True)
        time.sleep(interval)


def main():
    print("=" * 60)
    print("  Quartz Testnet Seed Node v0.1.0")
    print("  https://quartzchain.net")
    print("=" * 60)

    chain = QuartzChain()
    # P1 (2026-12-11): sync the consensus engine's difficulty to the chain's
    # clamped level — the templates-era estimator descended it on
    # burst-distorted gaps; the chain's load clamp holds the fleet-reachable
    # level the boards actually mine against.
    chain.consensus.current_difficulty = chain.current_difficulty
    QuartzAPIHandler.chain = chain

    # Gateway mode: forward consensus/mutating endpoints upstream
    relay_url = os.environ.get('QUARTZ_RELAY_URL', '').rstrip('/')
    if relay_url:
        if os.environ.get('QUARTZ_NO_MINER') != '1':
            # Local simulator + relay = two miners on divergent snapshots =
            # instant chain fork. Refuse loudly instead.
            raise SystemExit(
                "QUARTZ_RELAY_URL requires QUARTZ_NO_MINER=1 — a gateway "
                "node must never run its own mining simulator.")
        QuartzAPIHandler.relay_url = relay_url

    # Start mining simulator in background (unless disabled — two
    # simulators mining separate snapshots = instant chain fork)
    if os.environ.get('QUARTZ_NO_MINER') == '1':
        print("\n🛑 Mining simulator DISABLED (QUARTZ_NO_MINER=1) — standby/read-only node")
        peers = _resolve_peers()
        if peers:
            t = threading.Thread(target=standby_sync, daemon=True)
            t.start()
            print(f"🔄 Continuous p2p sync from {len(peers)} peer(s) "
                  f"(poll every {os.environ.get('QUARTZ_SYNC_INTERVAL', '30')}s)")
    if relay_url:
        print(f"⛏ Gateway mode: mining submits relay to {relay_url} — "
              f"point ESP32s at this node (LAN IP port "
              f"{QUARTZ_PORT})")
    elif os.environ.get('QUARTZ_NO_MINER') != '1':
        # Standby nodes (QUARTZ_NO_MINER=1, no relay) must never run a
        # simulator — it would mine on top of a synced snapshot and fork
        # the chain. (Was a bare `else` keyed on relay_url: bug.)
        miner_thread = threading.Thread(target=mining_simulator, args=(chain,), daemon=True)
        miner_thread.start()
        print(f"\n🚀 Mining simulator started ({len(DEMO_MINERS)} virtual ESP32s)")
    print(f"📡 API: http://localhost:{QUARTZ_PORT}")
    print(f"🔗 Chain height: {len(chain.blocks)}")
    print(f"💰 Total supply: {sum(chain.balances.values()) / 1e8:.1f} QZ")
    print()

    # Start HTTP server
    # Threading: a 31 MB snapshot transfer must never block a mining
    # submit (or any other request). Each connection gets its own thread;
    # the hot-swap sync already assumes concurrent handler threads.
    class QuartzHTTPServer(ThreadingHTTPServer):
        request_queue_size = 128

    server = QuartzHTTPServer(('0.0.0.0', QUARTZ_PORT), QuartzAPIHandler)
    server.daemon_threads = True

    # Flush pending chain state on TERM/INT so restarts never lose the
    # last block(s) written asynchronously (one 290MB save fits easily
    # inside systemd's default 90s stop timeout).
    def _flush_and_exit(signum, frame):
        try:
            chain.flush_save()
        except Exception:
            pass
        os._exit(0)

    signal.signal(signal.SIGTERM, _flush_and_exit)
    signal.signal(signal.SIGINT, _flush_and_exit)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n👋 Shutting down...")
        chain.flush_save()





QUARTZ_PORT = 21100

if __name__ == '__main__':
    main()
