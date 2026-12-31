"""
Quartz Consensus Engine — validates blocks, transactions, manages UTXO set,
handles fork choice and reorgs.

This module is the single source of truth for consensus rules.
All block/tx acceptance flows through here.

Spec: CONSENSUS.md
"""

import hashlib
import logging
import struct
import threading
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

from .blockchain import (
    Block, BlockHeader, Transaction, compute_merkle_root,
    get_block_reward, get_miner_reward,
    HEADER_SIZE, BLOCK_TIME, RETARGET_PERIOD, DIFFICULTY_BITS,
    INITIAL_REWARD, HALVING_INTERVAL, MAX_DIFFICULTY_CHANGE,
    retarget_difficulty_bits, derive_chain_difficulty, verify_checkpoint,
    split_block_reward,
)
from .crystal_hash import (crystal_hash_verify, crystal_hash_firmware,
                           check_difficulty, bits_to_target, SCRATCHPAD_SIZE,
                           BLANK_DEVICE_KEY)

# P1 verification cutover (2026-12-11): PoW mode — 'legacy' = the header hash
# is sha256(serialize(header)) (server-mined simulation blocks); 'adopt' =
# CrystalHash via crystal_hash_firmware over the as-mined input (the header
# serialized with its nonce field zeroed + the nonce appended as 8 LE bytes —
# exactly what the ESP32 boards hash). Set by testnet.py at startup.
P1_POW_MODE = 'legacy'
"""
Kolka equal-race calibration bounds (2026-12-16, Norman-approved) — mirrored
from testnet.py's CALIB_DELTA_FLOOR/CEIL. Sync/replay/fork paths have no access
to the seed's live served-bits state, so they accept claimed difficulty within
these bounds of the chain-derived default; the seed's submit path enforces the
EXACT served bits via expected_difficulty_override (testnet.py:3093).
"""
# 2026-12-19: floor widened −4 → −8. Data (freeze-guard-replay over the
# full 9163-block chain): per-miner calibration step-lag served claims
# up to 7 bits below the derived expected (h9106: claim 13 vs derived
# 20) — the serving clamp order let a stale last_served drag served bits
# below default−4 after a fast runtime climb. The serving side is fixed
# to keep future claims inside [default−4, default+8] (testnet.py
# calib_target_bits); −8 is the transitional tolerance covering the
# historical chain and rollout-era mixed serving. CEIL unchanged (+8 —
# observed max high-side delta exactly +8).
KOLKA_FLOOR = -8
KOLKA_CEIL = 8

# Freeze-guard replay (2026-12-19): the seed's emergency stall backstop
# (freeze_guard_next_bits, seed runtime) descends −1 bit per
# FREEZE_GUARD_MIN_INTERVAL_S while the tip is older than
# FREEZE_GUARD_STALL_MULTIPLE × target block time. The descent is
# wall-clock on the seed but replayable from headers alone: a block's
# timestamp gap vs its parent caps how deep the guard could have gone
# before that block was mined. Sync/replay/fork validation widens the
# Kolka window's lower bound by that depth (validate_block §4). These
# constants are the single source of truth — the seed runtime's guard
# imports them, so the live descent and the replay can never drift.
# MAX_DESCENT bounds the replay against timestamp inflation (a block may
# stamp up to 2 h ahead; uncapped that would buy ~115 replay bits — the
# cap keeps the worst case bounded while covering real stalls of many
# hours, e.g. the 2026-12-18/19 overnight 15→8 descent).
FREEZE_GUARD_STALL_MULTIPLE = 10
FREEZE_GUARD_MIN_INTERVAL_S = 60.0
FREEZE_GUARD_MAX_DESCENT_BITS = 16


def max_guard_descent_bits(gap_s: int, target_block_time: int) -> int:
    """Most bits the freeze guard could have descended before a block
    mined gap_s seconds after its parent — reproducible by an independent
    replayer from the two header timestamps alone.

    Mirrors freeze_guard_next_bits: descent starts once the tip is older
    than stall_multiple × target block time, then −1 bit per
    min_interval_s. The +1 covers the serve-time race where the first
    descent lands just past the threshold before the board's block is
    timestamped; FREEZE_GUARD_MAX_DESCENT_BITS bounds timestamp gaming.
    """
    threshold = FREEZE_GUARD_STALL_MULTIPLE * int(target_block_time)
    stale = int(gap_s) - threshold
    if stale <= 0:
        return 0
    return min(FREEZE_GUARD_MAX_DESCENT_BITS,
               1 + int(stale // int(FREEZE_GUARD_MIN_INTERVAL_S)))
"""
v090.2: registered mining device keys — full address → 64-hex key.
Populated by testnet's _load_miner_keys() push (the seed writes it on
registration; standby nodes read the same file). The adopt PoW matrix
tries these keys for keyed miners whose hashes don't reproduce keylessly
(previously every keyed submit died at block validation — the faucet
replenishment path was dead since the Dec-11 adopt flip).
"""
DEVICE_KEYS = {}


def set_device_keys(d):
    """Replace the registered device-key registry (address → key hex)."""
    DEVICE_KEYS.clear()
    DEVICE_KEYS.update(d or {})
from .crypto import validate_address, public_key_to_address, verify_signature
from .qip0001 import receipt_from_coinbase, validate_receipt as _validate_calreceipt
from .quantum_crypto import (
    MERKLE_AUTH_SIZE,
    QSIG_SIZE,
    WOTS_SIG_SIZE,
    verify_quantum_signature,
)

logger = logging.getLogger("quartz.consensus")

# ============================================================
# Constants (testnet defaults, overridden by mainnet config)
# ============================================================

MAX_BLOCK_SIZE = 100_000          # 100 KB
MAX_BLOCK_TXS = 10                # testnet limit
COINBASE_MATURITY = 100           # blocks before coinbase is spendable
MEMPOOL_MAX = 1000                # max mempool entries
MIN_RELAY_FEE = 1                 # sat/byte
TX_DATA_LIMIT = 256               # bytes
MAX_REORG_DEPTH = 2016            # one retarget period
ORPHAN_MAX_DEPTH = 72             # blocks
# 2026-12-15 (Review 03 §05): max seconds a header may lag its PARENT.
# Modest board clock skew still lands; decades-old claims do not.
TIMESTAMP_SKEW_S = 120
MEMPOOL_EXPIRY_HOURS = 72
MEMPOOL_MAX_TX_SIZE = 4096        # 4 KB
FOUNDER_TIMELOCK_BLOCKS = 2_102_400  # founder covenant: 2 years at 30 s blocks


# ============================================================
# Founder Timelock Covenant (docs/FOUNDER_TIMELOCK.md — P0-1)
# ============================================================
# Founder-mined coins are consensus-locked for 2 years: a coinbase output
# paying a configured founder address creates a UTXO with
# lock_until = height + FOUNDER_TIMELOCK_BLOCKS, and every node rejects
# any spend of a locked output before its unlock height. Coinbase maturity
# (COINBASE_MATURITY) rides the same mechanism while the covenant is
# active. Locks are stamped only on NEW outputs — activation never locks
# already-created coins, so the rule is safe to introduce mid-chain.
# Inert by default (testnet runs unlocked; mainnet/dry-run opts in).

_timelock_founder_scripts: Set[bytes] = set()
_timelock_enforced: bool = False
_timelock_activation_height: int = 0


def configure_timelock(founder_addresses: Optional[List[str]] = None,
                       enabled: Optional[bool] = None,
                       activation_height: Optional[int] = None) -> None:
    """Configure the founder-timelock covenant.

    founder_addresses: wallet addresses whose MINED (coinbase) coins are
    locked. v2 coinbases pay the wallet address directly, so the match is
    script_pubkey == address ASCII bytes. [] clears; None leaves untouched.
    enabled: master switch for covenant + maturity enforcement (both or
    neither). None leaves untouched.
    activation_height: covenant applies to coinbase outputs created at
    heights >= this (0 = active from genesis, the mainnet case). Keeping
    incremental application and UTXO-set rebuilds in agreement — a
    mid-chain activation locks only NEW coins, on every node, forever.
    """
    global _timelock_founder_scripts, _timelock_enforced
    global _timelock_activation_height
    if founder_addresses is not None:
        _timelock_founder_scripts = {
            a.encode('utf-8') for a in founder_addresses if a
        }
    if enabled is not None:
        _timelock_enforced = enabled
    if activation_height is not None:
        _timelock_activation_height = max(0, int(activation_height))


def timelock_enabled() -> bool:
    return _timelock_enforced


def timelock_status() -> dict:
    """Public covenant status (/api/v1/info, explorer)."""
    return {
        'enabled': _timelock_enforced,
        'blocks': FOUNDER_TIMELOCK_BLOCKS,
        'activation_height': _timelock_activation_height,
        'founder_addresses': sorted(
            s.decode('utf-8', 'replace') for s in _timelock_founder_scripts),
    }


def _is_coinbase_prev(prev_hash: bytes) -> bool:
    """True if the input's prev_hash marks a coinbase: legacy (all-zero)
    or v3 (4-byte big-endian height commit + 28 zero bytes, 2026-12-11).

    Mirrors the validator check in validate_transaction. The legacy-only
    checks silently skipped every block above height 0 in the balance
    creditor once coinbase v3 shipped (found 2026-12-11 on the fresh
    chain: 80+ blocks mined, zero miner balances credited).
    """
    if len(prev_hash) != 32:
        return False
    if prev_hash == b'\x00' * 32:
        return True
    return (prev_hash[4:] == b'\x00' * 28
            and int.from_bytes(prev_hash[:4], 'big') > 0)


def _output_lock_height(tx: Transaction, script_pubkey: bytes,
                        height: int) -> int:
    """Consensus spend-floor for a newly created output (0 = no lock).

    Coinbase outputs only (single null-prev input):
      - all coinbase outputs mature: height + COINBASE_MATURITY
      - outputs paying a founder address: height + FOUNDER_TIMELOCK_BLOCKS
    Regular transfer outputs are never locked by these rules — the
    covenant binds founder-MINED coins, not coins other people send the
    founder.
    """
    if not _timelock_enforced:
        return 0
    if height < _timelock_activation_height:
        return 0  # covenant not yet active at this height
    if len(tx.inputs) != 1 or not _is_coinbase_prev(tx.inputs[0][0]):
        return 0  # not a coinbase
    lock = height + COINBASE_MATURITY
    if script_pubkey in _timelock_founder_scripts:
        lock = max(lock, height + FOUNDER_TIMELOCK_BLOCKS)
    return lock


# ============================================================
# UTXO Set
# ============================================================

@dataclass
class UTXO:
    """An unspent transaction output."""
    txid: bytes          # 32 bytes
    index: int           # output index within the tx
    amount: int          # quartz-sats
    script_pubkey: bytes # 32 bytes (recipient address hash)
    created_height: int  # block height where this output was created
    lock_until: int = 0  # earliest height this output may be spent (0 = unlocked)

    @property
    def key(self) -> Tuple[bytes, int]:
        return (self.txid, self.index)


class UTXOSet:
    """
    Tracks unspent transaction outputs.

    Updated atomically per block:
    - New outputs from every tx are added
    - Spent inputs from every non-coinbase tx are removed
    """

    def __init__(self):
        self._utxos: Dict[Tuple[bytes, int], UTXO] = {}
        # Index by script_pubkey for fast balance queries
        self._by_script: Dict[bytes, List[Tuple[bytes, int]]] = {}

    def add(self, utxo: UTXO):
        self._utxos[utxo.key] = utxo
        self._by_script.setdefault(utxo.script_pubkey, []).append(utxo.key)

    def remove(self, txid: bytes, index: int) -> Optional[UTXO]:
        utxo = self._utxos.pop((txid, index), None)
        if utxo:
            lst = self._by_script.get(utxo.script_pubkey, [])
            try:
                lst.remove((txid, index))
            except ValueError:
                pass
        return utxo

    def get(self, txid: bytes, index: int) -> Optional[UTXO]:
        return self._utxos.get((txid, index))

    def has(self, txid: bytes, index: int) -> bool:
        return (txid, index) in self._utxos

    def get_balance(self, script_pubkey: bytes) -> int:
        """Sum all UTXOs for a given script_pubkey."""
        total = 0
        for txid, idx in self._by_script.get(script_pubkey, []):
            utxo = self._utxos.get((txid, idx))
            if utxo:
                total += utxo.amount
        return total

    def get_utxos_for(self, script_pubkey: bytes) -> List[UTXO]:
        """Get all UTXOs for a script_pubkey (for wallet tx construction)."""
        result = []
        for txid, idx in self._by_script.get(script_pubkey, []):
            utxo = self._utxos.get((txid, idx))
            if utxo:
                result.append(utxo)
        return result

    def __len__(self) -> int:
        return len(self._utxos)

    def snapshot(self) -> Dict[Tuple[bytes, int], UTXO]:
        """Deep copy of UTXO set (for reorg safety)."""
        return dict(self._utxos)

    def restore(self, snapshot: Dict[Tuple[bytes, int], UTXO]):
        """Restore from a snapshot."""
        self._utxos = dict(snapshot)
        self._by_script.clear()
        for key, utxo in self._utxos.items():
            self._by_script.setdefault(utxo.script_pubkey, []).append(key)


# ============================================================
# Mempool
# ============================================================

@dataclass
class MempoolEntry:
    """A transaction in the mempool."""
    tx: Transaction
    fee_sats: int
    size_bytes: int
    fee_per_byte: float
    received_at: float
    spends: Set[Tuple[bytes, int]]  # UTXOs this tx spends
    creates: List[Tuple[bytes, int]]  # UTXOs this tx creates


class Mempool:
    """
    Mempool — valid unconfirmed transactions ordered by fee-per-byte.

    Enforces:
    - No duplicate txids
    - No double-spends within mempool
    - Size limit (MEMPOOL_MAX entries)
    - Time-based expiry
    """

    def __init__(self, max_size: int = MEMPOOL_MAX):
        self._txs: Dict[bytes, MempoolEntry] = {}  # txid → entry
        self._spent_utxos: Set[Tuple[bytes, int]] = set()  # UTXOs spent by mempool txs
        self._max_size = max_size

    def add(self, tx: Transaction, utxo_set: UTXOSet,
            height: int = 0) -> Tuple[bool, str]:
        """
        Add a transaction to the mempool.

        height: the height the tx would confirm at (tip + 1). Spend
        floors (founder covenant / coinbase maturity) are checked against
        it; default 0 is maximally strict.

        Returns (success, reason).
        """
        txid = tx.txid

        # No duplicates
        if txid in self._txs:
            return (False, "already in mempool")

        # Size limit
        tx_size = len(tx.serialize())
        if tx_size > MEMPOOL_MAX_TX_SIZE:
            return (False, f"tx too large: {tx_size} bytes")

        # Validate the transaction
        is_valid, fee, spends, creates, reason = validate_transaction(
            tx, utxo_set, height=height)
        if not is_valid:
            return (False, reason)

        # Check fee
        if fee < MIN_RELAY_FEE * tx_size:
            return (False, f"fee {fee} below min relay {MIN_RELAY_FEE * tx_size}")

        # No double-spend within mempool
        for spend in spends:
            if spend in self._spent_utxos:
                return (False, "double-spend in mempool")

        # Evict if full
        if len(self._txs) >= self._max_size:
            self._evict_lowest()

        # Add
        entry = MempoolEntry(
            tx=tx,
            fee_sats=fee,
            size_bytes=tx_size,
            fee_per_byte=fee / tx_size if tx_size > 0 else 0,
            received_at=time.time(),
            spends=spends,
            creates=creates,
        )
        self._txs[txid] = entry
        self._spent_utxos |= spends

        return (True, "accepted")

    def remove(self, txid: bytes):
        """Remove a tx from the mempool (e.g., it was confirmed)."""
        entry = self._txs.pop(txid, None)
        if entry:
            self._spent_utxos -= entry.spends

    def remove_batch(self, txids: List[bytes]):
        """Remove multiple txs (block confirmation)."""
        for txid in txids:
            entry = self._txs.pop(txid, None)
            if entry:
                self._spent_utxos -= entry.spends

    def get(self, txid: bytes) -> Optional[MempoolEntry]:
        return self._txs.get(txid)

    def has(self, txid: bytes) -> bool:
        return txid in self._txs

    def size(self) -> int:
        return len(self._txs)

    def select_for_block(self, utxo_set: UTXOSet, max_txs: int = MAX_BLOCK_TXS,
                        max_size: int = MAX_BLOCK_SIZE,
                        height: int = 0) -> List[Transaction]:
        """
        Select transactions for a block template.

        height: the height of the block being built (tip + 1) — spend
        floors are re-checked against it.
        Greedy by fee-per-byte, respecting dependency ordering.
        """
        # Sort by fee-per-byte descending
        sorted_entries = sorted(
            self._txs.values(),
            key=lambda e: e.fee_per_byte,
            reverse=True
        )

        selected = []
        selected_spends: Set[Tuple[bytes, int]] = set()
        total_size = 0

        for entry in sorted_entries:
            if len(selected) >= max_txs:
                break
            if total_size + entry.size_bytes > max_size:
                continue

            # Check none of this tx's inputs are already selected
            if entry.spends & selected_spends:
                continue

            # Re-validate against current state (UTXO may have changed)
            is_valid, _, _, _, _ = validate_transaction(
                entry.tx, utxo_set, height=height)
            if not is_valid:
                continue

            selected.append(entry.tx)
            selected_spends |= entry.spends
            total_size += entry.size_bytes

        return selected

    def expire(self, max_age_seconds: int = MEMPOOL_EXPIRY_HOURS * 3600):
        """Remove expired transactions."""
        now = time.time()
        expired = [
            txid for txid, entry in self._txs.items()
            if now - entry.received_at > max_age_seconds
        ]
        for txid in expired:
            self.remove(txid)
        return len(expired)

    def _evict_lowest(self):
        """Evict the lowest fee-per-byte tx to make room."""
        if not self._txs:
            return
        lowest_txid = min(
            self._txs,
            key=lambda t: self._txs[t].fee_per_byte
        )
        self.remove(lowest_txid)

    def clear(self):
        self._txs.clear()
        self._spent_utxos.clear()

    def list_txs(self) -> List[MempoolEntry]:
        return list(self._txs.values())

    def snapshot(self):
        """Capture mempool state for rollback during reorgs."""
        return {
            'txs': {txid: entry for txid, entry in self._txs.items()},
            'spent': set(self._spent_utxos),
        }

    def restore(self, snap):
        """Restore mempool state from a snapshot()."""
        self._txs = dict(snap['txs'])
        self._spent_utxos = set(snap['spent'])


# ============================================================
# Transaction Validation
# ============================================================

def validate_transaction(tx: Transaction, utxo_set: UTXOSet,
                        is_coinbase: bool = False,
                        height: int = 0,
                        ots_used: Optional[Dict[str, int]] = None,
                        ) -> Tuple[bool, int, Set, List, str]:
    """
    Validate a transaction against the current UTXO set.

    If `ots_used` is provided (address → highest burned WOTS+ slot + 1),
    one-time slots are tracked in it and any reuse of a burned slot is
    rejected — reusing a one-time key is a catastrophic forgery risk.

    Returns:
        (is_valid, fee_sats, spends, creates, reason)
    """
    spends: Set[Tuple[bytes, int]] = set()
    creates: List[Tuple[bytes, int]] = []

    # --- Coinbase special case ---
    if is_coinbase:
        # Coinbase must have 1 "null" input and at least 1 output
        if len(tx.inputs) != 1:
            return (False, 0, spends, creates, "coinbase must have exactly 1 input")
        if len(tx.outputs) < 1:
            return (False, 0, spends, creates, "coinbase must have at least 1 output")

        # Coinbase input: null prev_txid (legacy) or the v3 BIP34-style
        # height commit — 4-byte big-endian height + 28 zero bytes (added
        # 2026-12-11 per external review 01: the legacy form committed only
        # height & 0xFF and collided TXIDs across heights 256 apart). The
        # height-match enforcement lives in validate_block (step 2b).
        prev_hash, idx, sig, pubkey = tx.inputs[0]
        is_legacy = prev_hash == b'\x00' * 32
        is_v3 = prev_hash[4:] == b'\x00' * 28 and int.from_bytes(prev_hash[:4], 'big') > 0
        if not (is_legacy or is_v3):
            return (False, 0, spends, creates,
                    "coinbase prev_hash must be null or commit the block height")

        # Output amount is checked at block level (reward + fees)
        # No UTXO validation needed for coinbase
        for i, (amount, script) in enumerate(tx.outputs):
            if amount <= 0:
                return (False, 0, spends, creates, f"coinbase output {i} amount must be positive")
            creates.append((tx.txid, i))

        return (True, 0, spends, creates, "valid coinbase")

    # --- Data-carrier (message) transactions ---
    # Zero-value txs with no inputs/outputs that carry only `data`
    # (messaging / IoT / name-registry layer). They create and spend
    # nothing, pay no fee, and have no UTXO-set impact. Included in
    # blocks by the miner alongside regular value transfers.
    if len(tx.inputs) == 0 and len(tx.outputs) == 0:
        if not tx.data:
            return (False, 0, spends, creates,
                    "empty transaction (no inputs, outputs or data)")
        if len(tx.data) > TX_DATA_LIMIT:
            return (False, 0, spends, creates,
                    f"data exceeds limit: {len(tx.data)} > {TX_DATA_LIMIT}")
        return (True, 0, spends, creates, "valid data carrier")

    # --- Regular transaction ---

    # Must have inputs and outputs
    if len(tx.inputs) == 0:
        return (False, 0, spends, creates, "no inputs")
    if len(tx.outputs) == 0:
        return (False, 0, spends, creates, "no outputs")

    # Data carrier limit
    if len(tx.data) > TX_DATA_LIMIT:
        return (False, 0, spends, creates, f"data exceeds limit: {len(tx.data)} > {TX_DATA_LIMIT}")

    # Sum inputs, check UTXOs exist, no double-spend within tx
    input_total = 0
    seen_inputs: Set[Tuple[bytes, int]] = set()

    for i, (prev_hash, idx, sig, pubkey) in enumerate(tx.inputs):
        key = (prev_hash, idx)

        # No double-spend within same tx
        if key in seen_inputs:
            return (False, 0, spends, creates, f"double-spend input {i}: duplicate")
        seen_inputs.add(key)

        # Check UTXO exists
        utxo = utxo_set.get(prev_hash, idx)
        if utxo is None:
            return (False, 0, spends, creates, f"input {i}: UTXO not found")
        if not utxo_set.has(prev_hash, idx):
            return (False, 0, spends, creates, f"input {i}: UTXO already spent")

        # Spend-floor enforcement (founder timelock covenant + coinbase
        # maturity). lock_until is stamped on the UTXO at creation time;
        # a spend is valid only in blocks at height >= lock_until.
        if utxo.lock_until and height < utxo.lock_until:
            return (False, 0, spends, creates,
                    f"input {i}: output locked until block {utxo.lock_until} "
                    f"(current height {height})")

        # Signature verification — two accepted forms:
        #   1. Ed25519-style: 64-byte signature + 32-byte pubkey. NOW FULLY
        #      VERIFIED (2026-12-18 chain-integrity audit): the wire message
        #      is from||to||amount_sats, reconstructed from tx contents —
        #      exactly what /api/v1/send and the faucet verify at intake —
        #      with the canonical sighash accepted as fallback for future
        #      full-tx-signing flows.
        #   2. WOTS+ quantum: QSIG_SIZE-byte signature + 32-byte Merkle-root
        #      pubkey. Fully verified here, and the one-time slot it burns
        #      is checked against `ots_used` so it can never be reused.
        if len(sig) == 64:
            if len(pubkey) != 32:
                return (False, 0, spends, creates, f"input {i}: invalid pubkey length")
            _from_addr = public_key_to_address(pubkey)
            _to_addr = (tx.outputs[0][1].decode('ascii', 'ignore')
                        if tx.outputs else '')
            _amt = tx.outputs[0][0] if tx.outputs else 0
            _wire_msg = f"{_from_addr}{_to_addr}{_amt}".encode()
            if (not verify_signature(pubkey, _wire_msg, sig)
                    and not verify_signature(pubkey, tx.sighash, sig)):
                return (False, 0, spends, creates,
                        f"input {i}: invalid Ed25519 signature")
        elif len(sig) == QSIG_SIZE:
            if len(pubkey) != 32:
                return (False, 0, spends, creates, f"input {i}: invalid pubkey length")
            if not verify_quantum_signature(pubkey, tx.sighash, sig):
                return (False, 0, spends, creates, f"input {i}: invalid WOTS+ signature")
            ots_idx = struct.unpack('<I', sig[WOTS_SIG_SIZE + MERKLE_AUTH_SIZE:])[0]
            if ots_used is not None:
                spender = public_key_to_address(pubkey)
                if ots_idx < ots_used.get(spender, 0):
                    return (False, 0, spends, creates,
                            f"input {i}: OTS slot {ots_idx} already used for {spender}")
                ots_used[spender] = ots_idx + 1
        else:
            return (False, 0, spends, creates, f"input {i}: invalid signature length")

        # Script check — the script_pubkey must bind the spender's key.
        # Accepted forms (testnet reference):
        #   1. sha256(pubkey)                 — standard hash-lock
        #   2. pubkey[:32]                    — raw pubkey lock (compat)
        #   3. address bytes derived from key — faucet-style address lock
        expected_script = hashlib.sha256(pubkey).digest()
        if utxo.script_pubkey != expected_script:
            if utxo.script_pubkey != pubkey[:32]:
                try:
                    addr_bytes = public_key_to_address(pubkey).encode()
                except Exception:
                    addr_bytes = b''
                if utxo.script_pubkey != addr_bytes:
                    return (False, 0, spends, creates,
                            f"input {i}: pubkey does not match UTXO script_pubkey")

        input_total += utxo.amount
        spends.add(key)

    # Sum outputs
    output_total = 0
    for i, (amount, script) in enumerate(tx.outputs):
        if amount <= 0:
            return (False, 0, spends, creates, f"output {i}: amount must be positive")
        # Script is either a 32-byte hash/pubkey lock, or the Base58
        # address bytes (26-34 chars) for address-keyed (faucet) outputs.
        if not (len(script) == 32 or 26 <= len(script) <= 34):
            return (False, 0, spends, creates,
                    f"output {i}: invalid script_pubkey length {len(script)}")
        output_total += amount
        creates.append((tx.txid, i))

    # Fee = inputs - outputs
    fee = input_total - output_total
    if fee < 0:
        return (False, 0, spends, creates,
                f"outputs exceed inputs: {output_total} > {input_total}")

    return (True, fee, spends, creates, "valid")


# ============================================================
# Block Validation
# ============================================================

def validate_block(block: Block, height: int, prev_block: Optional[Block],
                  utxo_set: UTXOSet, current_difficulty: int,
                  expected_difficulty: int,
                  skip_tx_validation: bool = False,
                  ots_used: Optional[Dict[str, int]] = None,
                  difficulty_bounds: Optional[Tuple[int, int]] = None,
                  target_block_time: Optional[int] = None,
                  ) -> Tuple[bool, str, int]:
    """
    Validate a block against consensus rules.

    Returns:
        (is_valid, reason, total_fees)

    Does NOT mutate the UTXO set — caller must apply_block() after validation.

    skip_tx_validation=True performs structural checks only (PoW, merkle,
    linkage, difficulty, timestamp). Used for indexing fork blocks before
    deciding whether to reorg; stateful tx checks run during reorg.
    """

    # 1. Structural
    if block.header is None:
        return (False, "missing header", 0)
    if len(block.transactions) == 0:
        return (False, "no transactions", 0)
    if len(block.transactions) > MAX_BLOCK_TXS:
        return (False, f"too many txs: {len(block.transactions)} > {MAX_BLOCK_TXS}", 0)

    # Check serialized block size
    block_size = len(block.serialize())
    if block_size > MAX_BLOCK_SIZE:
        return (False, f"block too large: {block_size} > {MAX_BLOCK_SIZE}", 0)

    # 2. PoW — hash must meet difficulty target
    # Leading-zero-bits semantics (target = 2^(256-bits)). check_difficulty
    # is the single shared implementation — aligned with this formula on
    # 2026-12-10 (it used to decode Bitcoin compact bits; that mismatch was
    # the Dec 2026 external audit's difficulty-encoding trap).
    header_hash = block.header.hash
    if P1_POW_MODE == 'adopt':
        # CrystalHash PoW over the as-mined input, across the fleet's
        # firmware variants (scratchpad sizes × HMAC modes — the SAME
        # matrix the stage-1 verify lane uses; the consensus check with
        # default args matched no fleet board). The stored header IS the
        # board's as-mined buffer (it submits it verbatim); exactly one
        # variant reproduces the board's target-meeting hash.
        # Verify over the board's EXACT as-mined input when the caller
        # stashed it (P1 adoption path): raw submitted header bytes + the
        # submitted nonce appended. block.header.serialize() embeds the
        # nonce into the header's nonce field; boards whose mining buffer
        # keeps that field at 0 (classic builds append the nonce without
        # embedding) hashed a different input, so the re-serialized form
        # never reproduces their proof. Falls back to serialize() for
        # callers that don't stash (legacy/external paths — unchanged).
        _ser = getattr(block, '_p1_raw_header', None) or block.header.serialize()
        _p1_nonce = getattr(block, '_p1_nonce', block.header.nonce)
        # Sync/replay path: a deserialized block carries no _p1_raw_header
        # stash, and classic boards' as-mined buffer keeps the nonce FIELD
        # at 0 (nonce appended separately) — the re-serialized (nonce-
        # embedded) form never reproduces their proof (2026-12-11: pi-node
        # sync rejected every classic-board block and fell back to trusting
        # the whole snapshot). Try the as-stored form first (C3 boards
        # embed the nonce; the raw stash hits here too), then the
        # zeroed-nonce-field form = the classic as-mined input.
        _cands = [_ser]
        if len(_ser) == 80 and not getattr(block, '_p1_raw_header', None):
            _cands.append(_ser[:76] + b'\x00\x00\x00\x00')
        # v090.2: keyed candidates — the submit-path stash (the exact key
        # that verified the share) then the registered-key registry
        # (sync/replay paths on standby nodes).
        _dk_opts = []
        _stash_dk = getattr(block, '_p1_device_key', None)
        if _stash_dk:
            try:
                _dk_opts.append(bytes.fromhex(_stash_dk) if isinstance(_stash_dk, str)
                                else bytes(_stash_dk))
            except Exception:
                pass
        for _khex in (DEVICE_KEYS or {}).values():
            try:
                _kb = bytes.fromhex(_khex)
            except Exception:
                continue
            if _kb not in _dk_opts:
                _dk_opts.append(_kb)
        # 2026-12-31: the blank key — what a board with no eFuse mining key
        # hashes with (crystal_hash.BLANK_DEVICE_KEY). It was in no matrix,
        # so such boards landed only luck passes (19 of the Heltec V3's 25
        # blocks came through under other miners' registered keys). It goes
        # AFTER the registry: everything that verified before is found at
        # the same place in the order. Public by construction — this is
        # compatibility for keyless boards, not attestation.
        if BLANK_DEVICE_KEY not in _dk_opts:
            _dk_opts.append(BLANK_DEVICE_KEY)
        header_hash = None
        for _cand in _cands:
            for _sz in (16384, 32768, SCRATCHPAD_SIZE):
                for _fb in (True, False):
                    _vh = crystal_hash_firmware(_cand, _p1_nonce,
                                                scratchpad_size=_sz,
                                                software_hmac_fallback=_fb)
                    if check_difficulty(_vh, block.header.difficulty_target):
                        header_hash = _vh
                        break
                if header_hash is not None:
                    break
                # v090.2: keyed variants — device_key overrides the software
                # fallback (HMAC with the registered key). Unlocks registered
                # keyed miners whose hashes never reproduce keylessly.
                for _dk in _dk_opts:
                    _vh = crystal_hash_firmware(_cand, _p1_nonce,
                                                scratchpad_size=_sz,
                                                software_hmac_fallback=True,
                                                device_key=_dk)
                    if check_difficulty(_vh, block.header.difficulty_target):
                        header_hash = _vh
                        break
                if header_hash is not None:
                    break
            if header_hash is not None:
                break
        if header_hash is None:
            print(f"🔍 P1 PoW diag: hdr {_ser.hex()} nonce {block.header.nonce} target {block.header.difficulty_target}")
            return (False, "PoW does not meet difficulty target", 0)
    if not check_difficulty(header_hash, block.header.difficulty_target):
        return (False, "PoW does not meet difficulty target", 0)

    # 2b. Coinbase v3 height commit + duplicate-outpoint guard
    # (2026-12-11, per external review 01: the legacy coinbase committed
    # only height & 0xFF — 98.4% of TXIDs were repeats and coinbase
    # outpoints overwrote each other in the UTXO set. New coinbases commit
    # the full height in the first input's prev_hash slot; legacy all-zero
    # coinbases decode to height 0 and are grandfathered. The duplicate
    # guard runs on the tip path only — fork indexing must stay possible
    # for same-miner-same-height forks where coinbases legitimately share
    # a TXID.)
    if block.transactions:
        cb = block.transactions[0]
        if cb.inputs:
            committed = int.from_bytes(cb.inputs[0][0][:4], 'big')
            if committed != 0 and committed != height:
                return (False,
                        f"coinbase height commit mismatch: {committed} != {height}", 0)
            if not skip_tx_validation and (cb.txid, 0) in utxo_set._utxos:
                return (False, "coinbase outpoint already exists (duplicate TXID)", 0)

    # 3. Chain linkage
    if prev_block is not None:
        if block.header.prev_block_hash != prev_block.header.hash:
            return (False, "prev_hash does not match tip", 0)

    # 4. Difficulty must match expected — exactly when the caller knows the
    # served bits (seed submit path, via expected_difficulty_override), or
    # within the Kolka calibration bounds on sync/replay paths where per-miner
    # served bits are seed-live state and not chain data (2026-12-18: enables
    # equal-race calibrated blocks to cross-validate).
    # 2026-12-19 freeze-guard replay: while the tip is stale the seed's
    # emergency backstop descends BELOW the derived expected — by design
    # (Review 03 §05) but outside the old window's reach, so every
    # guard-descended block was born invalid on every other node (the
    # refnode reject→resync churn of Dec 18/19 and the reorg rollback
    # "difficulty mismatch: 14 != 10"). The descent is wall-clock on the
    # seed yet replayable from headers: the block's timestamp gap vs its
    # parent caps how deep the guard could have gone before mining. The
    # window's lower bound widens by exactly that depth when the caller
    # supplies target_block_time; claims deeper than replayable stay
    # invalid, claims above expected still need the Kolka headroom. The
    # exact-match branch is unchanged — the seed knows the served bits,
    # and its own runtime already reflects the descent.
    _guard_floor = 0
    if prev_block is not None and target_block_time is not None:
        _guard_floor = max_guard_descent_bits(
            block.header.timestamp - prev_block.header.timestamp,
            target_block_time)
    if difficulty_bounds is not None:
        _lo, _hi = difficulty_bounds
        if not (expected_difficulty + _lo - _guard_floor
                <= block.header.difficulty_target
                <= expected_difficulty + _hi):
            return (False,
                    f"difficulty mismatch: {block.header.difficulty_target} "
                    f"outside [{expected_difficulty + _lo - _guard_floor}, "
                    f"{expected_difficulty + _hi}]",
                    0)
    elif block.header.difficulty_target != expected_difficulty:
        return (False,
                f"difficulty mismatch: {block.header.difficulty_target} != {expected_difficulty}",
                0)

    # 5. Timestamp sanity (2026-12-15, Review 03 §05: chain-relative bounds)
    #    - never more than 2 h ahead of wall clock (unchanged), and
    #    - no more than TIMESTAMP_SKEW_S behind the PARENT — the old rule
    #      allowed ANY past timestamp, so arbitrarily old headers could
    #      distort the work-rate controller's timestamp span. Modest board
    #      clock skew still lands. prev_block=None (fork pre-validation)
    #      skips the lower bound; the reorg apply path re-validates with
    #      the real parent.
    now = int(time.time())
    if block.header.timestamp > now + 2 * 3600:
        return (False, "timestamp too far in future", 0)
    if (prev_block is not None
            and block.header.timestamp
            < prev_block.header.timestamp - TIMESTAMP_SKEW_S):
        return (False, "timestamp too far behind parent", 0)

    # 6. Merkle root
    tx_hashes = [tx.txid for tx in block.transactions]
    computed_merkle = compute_merkle_root(tx_hashes)
    if block.header.merkle_root != computed_merkle:
        return (False, "merkle root mismatch", 0)

    # 7-9. Transaction validation (skipped for fork-block indexing —
    # those checks run with the correct UTXO view during reorg)
    total_fees = 0
    if not skip_tx_validation:
        # One-time-signature view for this block: seeded from caller state
        # (catches cross-block slot reuse) and extended as txs validate
        # (catches reuse within the same block).
        block_ots = ots_used if ots_used is not None else {}
        # 7. Coinbase validation
        coinbase = block.transactions[0]
        is_valid, _, _, _, reason = validate_transaction(coinbase, utxo_set,
                                                           is_coinbase=True, height=height)
        if not is_valid:
            return (False, f"invalid coinbase: {reason}", 0)

        # 8. Reward + fees
        spent_in_block: Set[Tuple[bytes, int]] = set()

        # Validate each non-coinbase tx
        for i, tx in enumerate(block.transactions[1:], start=1):
            is_valid, fee, spends, _, reason = validate_transaction(tx, utxo_set,
                                                                     height=height,
                                                                     ots_used=block_ots)
            if not is_valid:
                return (False, f"tx {i} invalid: {reason}", 0)

            # No double-spend within block
            for spend in spends:
                if spend in spent_in_block:
                    return (False, f"tx {i}: double-spend within block", 0)
            spent_in_block |= spends

            total_fees += fee

        # 9. Coinbase output = reward + fees
        expected_reward = get_block_reward(height)
        expected_coinbase_output = expected_reward + total_fees

        # For testnet: full reward to miner (no split)
        # For mainnet: miner gets 85%, but coinbase tx carries full amount
        # and the split happens at the protocol level via multiple outputs
        coinbase_output = sum(amt for amt, _ in coinbase.outputs)
        if coinbase_output != expected_coinbase_output:
            # On testnet, allow overpayment (miner can take less)
            if coinbase_output > expected_coinbase_output:
                return (False,
                        f"coinbase overpays: {coinbase_output} > {expected_coinbase_output}",
                        0)
            # Underpayment is OK (miner just gets less)

    # 10. Checkpoint verification
    if not verify_checkpoint(height, header_hash):
        return (False, "checkpoint mismatch", 0)

    return (True, "valid", total_fees)


# ============================================================
# Block Application (UTXO set update)
# ============================================================

def apply_block(block: Block, height: int, utxo_set: UTXOSet,
                spent_log: list = None,
                storage=None) -> List[Tuple[bytes, int]]:
    """
    Apply a validated block to the UTXO set.

    - Removes spent inputs (from non-coinbase txs)
    - Adds new outputs (from all txs)
    - Records burned WOTS+ one-time slots in `storage` (if given) so
      future validation can reject slot reuse

    If `spent_log` is a list, removed UTXO objects are appended to it
    (undo log for reorgs).

    Returns list of confirmed txids (for mempool cleanup).
    """
    confirmed_txids = []

    for tx in block.transactions:
        confirmed_txids.append(tx.txid)

        # Add outputs to UTXO set (coinbase outputs may carry a consensus
        # spend-floor: founder covenant / coinbase maturity)
        for i, (amount, script) in enumerate(tx.outputs):
            utxo = UTXO(
                txid=tx.txid,
                index=i,
                amount=amount,
                script_pubkey=script,
                created_height=height,
                lock_until=_output_lock_height(tx, script, height),
            )
            utxo_set.add(utxo)

    # Remove spent inputs (non-coinbase only)
    for tx in block.transactions[1:]:
        for prev_hash, idx, sig, pubkey in tx.inputs:
            removed = utxo_set.remove(prev_hash, idx)
            if removed is not None and spent_log is not None:
                spent_log.append(removed)

    # Record burned WOTS+ one-time slots. Persistence detail — recording
    # must never break block application.
    if storage is not None:
        for tx in block.transactions[1:]:
            for prev_hash, idx, sig, pubkey in tx.inputs:
                if len(sig) == QSIG_SIZE:
                    try:
                        ots_idx = struct.unpack(
                            '<I', sig[WOTS_SIG_SIZE + MERKLE_AUTH_SIZE:])[0]
                        storage.record_signature(
                            public_key_to_address(pubkey), ots_idx,
                            tx.txid, height)
                    except Exception:
                        logger.warning("failed to record OTS usage for tx %s",
                                       tx.txid.hex())

    return confirmed_txids


def undo_block(block: Block, utxo_set: UTXOSet,
               spent_log: list = None) -> List[Transaction]:
    """
    Undo a block (for reorgs).

    - Removes created outputs
    - Re-adds spent inputs from the undo log (if provided)

    Returns list of txs to return to mempool.
    """
    # Remove outputs created by this block (reverse order for safety)
    for tx in reversed(block.transactions):
        for i, (amount, script) in enumerate(tx.outputs):
            utxo_set.remove(tx.txid, i)

    # Re-add spent inputs from the undo log (most-recently-spent first)
    if spent_log:
        for utxo in reversed(spent_log):
            utxo_set.add(utxo)

    return [tx for tx in block.transactions
            if tx.inputs and not _is_coinbase_prev(tx.inputs[0][0])]


# ============================================================
# Fork Choice
# ============================================================

def chain_work(difficulty_bits: int) -> int:
    """
    Calculate work represented by a block at given difficulty.

    work = 2^256 / (target + 1)
    """
    # Higher bits = more work (monotonic — sufficient for fork choice).
    # bits_to_target is the shared encoding: identical to 1 << (256-bits)
    # for 1 <= bits <= 256, and it cannot raise on out-of-range values.
    target = int.from_bytes(bits_to_target(difficulty_bits), 'big')
    return (1 << 256) // (target + 1)


# ============================================================
# Consensus Engine
# ============================================================

class ConsensusEngine:
    """
    The consensus engine — single source of truth for block/tx acceptance.

    Wraps the chain, UTXO set, and mempool. All block/tx operations
    go through this class.
    """

    def __init__(self, blocks: List[Block], balances: Dict[str, int],
                 current_difficulty: int, block_time: int = 30,
                 retarget_period: int = 1, storage=None,
                 founder_addresses: Optional[List[str]] = None,
                 founder_activation_height: int = 0):
        self.blocks = blocks
        self.utxo_set = UTXOSet()
        self.mempool = Mempool()
        self.current_difficulty = current_difficulty
        self.block_time = block_time
        self.retarget_period = retarget_period
        # 2026-12-15 (Review 03 §05): the post-load warm-up hold is RETIRED
        # — the work-rate controller reads pure chain headers, so a restart
        # sees the same window it saw before; the warm-up was a wall-clock-
        # era band-aid and a local-state dependence (an independent replayer
        # could not reproduce it). Difficulty is now chain-derived at boot,
        # after accepts and after reorgs (derive_chain_difficulty).
        self._initial_difficulty = current_difficulty
        self.balances = balances  # legacy balance dict (for compatibility)
        self.storage = storage  # optional persistence (OTS slot tracking)

        # QIP-0001 commit-bits (2026-12-21): calibration receipt index —
        # payout address -> job_bits of the miner's most recent PRIOR
        # receipt on-chain. This is the damping state (last_served) for
        # deterministic recomputation; it replaces the serving layer's
        # runtime ent['last_served'] for calibrated blocks. Rebuilt on
        # init/reorg from chain scan; maintained on Path-A accepts.
        self._receipt_index: Dict[str, int] = {}
        self._receipt_undo: Dict[int, tuple] = {}   # height -> (addr, prev_bits)

        # Founder timelock covenant (P0-1): a non-empty founder address
        # list activates it — locks are stamped on new coinbase outputs
        # from now on, and spends of locked outputs are rejected. None/[]
        # leaves the covenant off.
        if founder_addresses is not None:
            configure_timelock(founder_addresses,
                               enabled=bool(founder_addresses),
                               activation_height=founder_activation_height)
        self._orphan_blocks: Dict[bytes, List[Block]] = {}  # prev_hash → orphans

        # Fork-tracking structures:
        # _block_index: every known fork/orphan block (strong refs — these
        #               exist only in memory), by hash
        # _main_height: active-chain blocks keyed hash→height (sqlite lane:
        #               resolved through the lazy list instead of pinning)
        # _children: parent hash → list of child hashes (fork tree)
        # _undo_log: block hash → [UTXO] spent while applying that block
        self._block_index: Dict[bytes, Block] = {}
        self._main_height: Dict[bytes, int] = {}
        self._children: Dict[bytes, List[bytes]] = {}
        # Fork-tree heights: hash → height for fork/orphan blocks (main-
        # chain heights live in _main_height). Needed so a fork block whose
        # PARENT is another fork block validates at its true branch height —
        # the old code fell back to the tip height, failing the coinbase
        # height commitment for every deep branch (Review 04 P0-3 follow-
        # up, 2026-12-16: exposed by the length-gate removal).
        self._fork_heights: Dict[bytes, int] = {}
        # block hash → [UTXO] spent while applying that block. Rebuilt
        # deterministically from blocks during _rebuild_utxo_set (Review 04
        # P1-5, 2026-12-16): a reorg after restart must restore the inputs
        # pre-restart blocks consumed, which needs the log populated from
        # chain data — an empty log silently destroys those UTXOs.
        self._undo_log: Dict[bytes, List[UTXO]] = {}
        # Cumulative chainwork of the active chain (Review 04 P0-2):
        # Σ chain_work(bits). Maintained incrementally at every mutation
        # (init rebuild, Path-A accept, reorg undo/apply/rollback) and
        # exposed as .chainwork for chainwork-based peer selection.
        self._chainwork = 0

        # 2026-12-15 P0 (Jaroslav Review 03 §03/§04): one re-entrant engine
        # state lock. Every state transition (accept_block in all paths,
        # reorgs, mempool mutation) serializes under it. The whole
        # validate → apply → append span is atomic per call: a concurrent
        # caller re-reads the committed tip and is rejected as a fork
        # instead of appending a sibling. RLock because accept_block →
        # _handle_fork/_reorg → _process_orphans → accept_block re-enters.
        # Lock ordering with the HTTP layer (testnet.py):
        #   _tpl_build_lock → _state_lock → _save_lock (never reversed).
        # The engine never acquires HTTP-layer locks, so nesting is safe.
        self._state_lock = threading.RLock()

        # Build UTXO set from existing blocks (if they have txs)
        self._rebuild_utxo_set()

        # Index existing chain (height-keyed — the sqlite lane must not
        # pin every Block in RAM; fork-tree lookups resolve through the
        # lazy list)
        for _h, _b in enumerate(self.blocks):
            self._index_main_chain(_b, _h)

    def _rebuild_utxo_set(self):
        """Rebuild UTXO set, undo log and cumulative chainwork from all
        blocks in chain."""
        self.utxo_set = UTXOSet()
        self._chainwork = 0
        for height, block in enumerate(self.blocks):
            self._chainwork += chain_work(block.header.difficulty_target)
            _receipt, _addr = receipt_from_coinbase(block)
            if _receipt is not None and _addr:
                self._receipt_index[_addr] = _receipt['job_bits']
            for tx in block.transactions:
                # Add outputs (covenant spend-floors recomputed from
                # consensus rules — rebuilds are rule-faithful by design)
                for i, (amount, script) in enumerate(tx.outputs):
                    self.utxo_set.add(UTXO(
                        txid=tx.txid,
                        index=i,
                        amount=amount,
                        script_pubkey=script,
                        created_height=height,
                        lock_until=_output_lock_height(tx, script, height),
                    ))

            # Remove spent inputs (non-coinbase only) and record them in
            # the undo log — a reorg after restart must restore the inputs
            # pre-restart blocks consumed (Review 04 P1-5, 2026-12-16).
            for tx in block.transactions[1:]:
                for prev_hash, idx, _, _ in tx.inputs:
                    _spent = self.utxo_set.remove(prev_hash, idx)
                    if _spent is not None:
                        self._undo_log.setdefault(block.header.hash, []).append(_spent)

        logger.info(f"UTXO set rebuilt: {len(self.utxo_set)} outputs, "
                    f"{len(self._undo_log)} undo entries from {len(self.blocks)} blocks")

    @property
    def chainwork(self) -> int:
        """Cumulative chainwork of the active chain (Review 04 P0-2).
        Peer selection compares this — height alone can favor a longer
        low-work chain."""
        return self._chainwork

    @property
    def height(self) -> int:
        return len(self.blocks) - 1

    @property
    def tip(self) -> Block:
        return self.blocks[-1]

    def get_expected_difficulty(self, height: int) -> int:
        """Calculate expected difficulty for the next block."""
        if height == 0 or height % self.retarget_period != 0:
            return self.current_difficulty

        # Retarget
        if len(self.blocks) < self.retarget_period + 1:
            return self.current_difficulty

        old_diff = self.current_difficulty
        new_diff = retarget_difficulty_bits(
            old_diff, self.blocks, self.block_time
        )
        if new_diff != old_diff:
            logger.info(f"📐 Difficulty retarget at block {height}: "
                       f"{old_diff} → {new_diff} bits")
        return new_diff

    def validate_new_block(self, block: Block,
                           expected_difficulty_override: int = None) -> Tuple[bool, str, int]:
        """
        Validate a block that extends the current tip.

        Returns (is_valid, reason, total_fees).
        """
        height = len(self.blocks)
        # Single source of truth: the expected difficulty IS the current
        # difficulty — the header claims it, the miner mines it, and this
        # check validates it. The estimator (get_expected_difficulty) is
        # applied post-accept in accept_block's retarget update. The
        # divergence between the two was the root cause of the 2026-12-11
        # 01:24-01:53 PoW-reject loop (mined-vs-claimed mismatch).
        # 2026-12-16 equal-race: the seed MAY serve per-miner difficulty
        # (Kolka calibration) — the adopt path passes the SERVED job's
        # target_bits so the header-vs-served check stays exact. Without
        # the override the expected difficulty IS the current difficulty
        # (unchanged behavior for every other caller).
        expected_diff = (expected_difficulty_override
                         if expected_difficulty_override is not None
                         else self.current_difficulty)

        # Seed the one-time-slot view from storage so slots burned in
        # earlier blocks can never be reused (cross-block WOTS+ rule).
        ots_seed: Dict[str, int] = {}
        if self.storage is not None:
            for tx in block.transactions:
                for _, _, sig, pubkey in tx.inputs:
                    if len(sig) == QSIG_SIZE:
                        addr = public_key_to_address(pubkey)
                        if addr not in ots_seed:
                            state = self.storage.get_address_state(addr)
                            if state is not None:
                                ots_seed[addr] = state.wots_used

        _vres = validate_block(
            block=block,
            height=height,
            prev_block=self.tip,
            utxo_set=self.utxo_set,
            current_difficulty=self.current_difficulty,
            expected_difficulty=expected_diff,
            ots_used=ots_seed,
            difficulty_bounds=(None if expected_difficulty_override is not None
                               else (KOLKA_FLOOR, KOLKA_CEIL)),
            target_block_time=self.block_time,
        )
        if not _vres[0]:
            return _vres

        # QIP-0001 commit-bits (2026-12-21): a coinbase carrying a CALRECEIPT
        # is validated by DETERMINISTIC RECOMPUTATION — the header's
        # difficulty_target must equal what the committed inputs + the
        # miner's prior ON-CHAIN receipt produce. Stricter-only soft-fork:
        # blocks without a receipt follow the legacy rules above unchanged.
        _receipt, _raddr = receipt_from_coinbase(block)
        if _receipt is not None:
            _last_served = (self._receipt_index.get(_raddr)
                            if _raddr else None)
            _rerr = _validate_calreceipt(block, _receipt, _raddr,
                                         _last_served, self.block_time)
            if _rerr:
                return (False, _rerr, 0)

        return _vres

    def accept_block(self, block: Block,
                     expected_difficulty: int = None) -> Tuple[bool, str]:
        """
        Validate and accept a new block — SERIALIZED (2026-12-15 P0).

        The engine-level _state_lock makes the entire validate → apply →
        append span atomic per call across ALL callers (HTTP submits, the
        seed's own miner, peer sync). This is the consensus-level fix for
        the sibling race Jaroslav reproduced in Review 03: two workers
        could both validate against the same parent before either
        appended, producing a broken chain (25 historical orphans,
        1,050 QZ ledger drift). The HTTP-layer _tpl_build_lock (2026-12-13)
        only covered one route; the internal miner and sync paths called
        straight into the engine.

        Expensive PoW prechecks currently run inside the lock — at testnet
        scale validation cost is negligible next to the race it closes.
        If that ever matters, a precheck may move outside ONLY if parent,
        expected difficulty and UTXO-dependent rules are rechecked against
        current state inside the lock (Review 03 §04 P0-1).

        Path A — block extends the current tip: validate + apply + append.
        Path B — block extends a known non-tip block (fork): index it and
                 reorg if its branch has more cumulative work than the
                 active chain from the fork point.
        Path C — parent unknown: park it in the orphan pool.

        Returns (success, reason).
        """
        with self._state_lock:
            return self._accept_block_impl(block, expected_difficulty)

    def _accept_block_impl(self, block: Block,
                           expected_difficulty: int = None) -> Tuple[bool, str]:
        """accept_block body — caller MUST hold self._state_lock (RLock
        makes the re-entrant paths safe)."""
        # Structural validation (PoW, size, merkle, difficulty sanity)
        # Parent-specific checks (linkage, difficulty) happen per-path below.
        prev_hash = block.header.prev_block_hash

        if prev_hash == self.tip.header.hash:
            # Path A: extends tip — full validation against current state
            is_valid, reason, total_fees = self.validate_new_block(
                block, expected_difficulty_override=expected_difficulty)
            if not is_valid:
                return (False, reason)

            height = len(self.blocks)
            spent_log = []
            confirmed_txids = apply_block(block, height, self.utxo_set, spent_log,
                                          storage=self.storage)
            self._undo_log[block.header.hash] = spent_log

            # Remove confirmed txs from mempool
            self.mempool.remove_batch(confirmed_txids)

            # Update balances (legacy compatibility)
            self._update_balances(block, height, spent_utxos=spent_log)

            # Add to chain + index (height-keyed main-chain entry)
            self.blocks.append(block)
            self._index_main_chain(block, height)
            self._chainwork += chain_work(block.header.difficulty_target)

            # QIP-0001: record this block's calibration receipt as the
            # miner's damping state (last_served) for the NEXT calibrated
            # block. Undo snapshots allow reorg restore.
            _receipt, _raddr = receipt_from_coinbase(block)
            if _receipt is not None and _raddr:
                self._receipt_undo[height] = (_raddr,
                                              self._receipt_index.get(_raddr))
                self._receipt_index[_raddr] = _receipt['job_bits']

            # Difficulty: chain-derived (2026-12-15, Review 03 §05) — one
            # shared function over pure chain data replaces the inline
            # pre-append retarget and the warm-up hold. At a retarget
            # boundary this equals the old call exactly (base = the accepted
            # block's enforced-claimed target, window = the parent-ending
            # chain); between boundaries it carries over.
            self.current_difficulty = derive_chain_difficulty(
                self.blocks, self.retarget_period, self.block_time,
                default_bits=self._initial_difficulty)

            # Process orphans that might connect now
            self._process_orphans()

            logger.info(f"✅ Block #{height} accepted — {len(block.transactions)} txs, "
                       f"fee={total_fees/1e8:.4f} QZ, utxos={len(self.utxo_set)}")

            return (True, "accepted")

        # Path B/C: fork or orphan
        return self._handle_fork(block)

    def _index_block(self, block: Block):
        """Add a block to the fork-tree index (strong ref — fork/orphan
        blocks live only in memory). Main-chain blocks are height-keyed
        instead (see _index_main_chain) so the sqlite storage lane doesn't
        pin the whole chain in RAM."""
        h = block.header.hash
        if h in self._block_index or h in self._main_height:
            return
        self._block_index[h] = block
        ph = block.header.prev_block_hash
        ph_height = self._main_height.get(ph)
        if ph_height is None:
            ph_height = self._fork_heights.get(ph)
        self._fork_heights[h] = (ph_height + 1) if ph_height is not None \
            else len(self.blocks)
        self._children.setdefault(ph, []).append(h)

    def _rebuild_receipt_index(self):
        """QIP-0001: rebuild the calibration-receipt damping index from the
        active chain (used at init and after reorgs)."""
        self._receipt_index = {}
        self._receipt_undo = {}
        for height, blk in enumerate(self.blocks):
            _receipt, _addr = receipt_from_coinbase(blk)
            if _receipt is not None and _addr:
                self._receipt_index[_addr] = _receipt['job_bits']

    def _index_main_chain(self, block: Block, height: int):
        """Height-key a main-chain block (2026-12-13 sqlite storage port).

        The old fork-tree index stored hash→Block for EVERY block, pinning
        the whole chain in RAM and defeating LazyBlockList (a Pi Zero 2 W
        would still hold all ~7k blocks). Main-chain blocks are now keyed
        hash→height and resolved through the lazy list (DB-backed) on the
        two fork-tree lookup sites; fork/orphan blocks keep their strong
        refs (they exist only in memory). Consensus semantics unchanged:
        same blocks resolve, same fork handling — the height invariant
        (hash→height holds only while that block sits at that height on
        the active chain) is maintained by every mutation path: Path-A
        append, reorg pop (entry pinned + removed), reorg apply, rollback
        (rebuilt from the snapshot).
        """
        h = block.header.hash
        self._main_height[h] = height
        self._children.setdefault(block.header.prev_block_hash, []).append(h)
        # promoted from fork/orphan storage (reorg-applied branch blocks):
        # the strong ref is no longer needed
        self._block_index.pop(h, None)

    def _pin_fork_block(self, block: Block):
        """Keep an un-main-chained block (reorg-popped) strongly reachable
        for the fork tree — mirrors the old index behavior where popped
        blocks stayed indexed and forks of abandoned chains could still
        attach."""
        self._block_index.setdefault(block.header.hash, block)
        self._main_height.pop(block.header.hash, None)

    def _resolve_known_block(self, block_hash: bytes) -> Optional[Block]:
        """Fork-tree resolution: strong refs (fork/orphan/popped blocks)
        first, then main-chain blocks through the lazy list."""
        blk = self._block_index.get(block_hash)
        if blk is not None:
            return blk
        height = self._main_height.get(block_hash)
        if height is not None:
            try:
                blk = self.blocks[height]
            except IndexError:
                return None
            if blk is not None and blk.header.hash == block_hash:
                return blk
            return None  # invariant breach — treat as unknown
        return None

    def _handle_fork(self, block: Block) -> Tuple[bool, str]:
        """
        Handle a block that doesn't extend the current tip.

        - Parent unknown → orphan pool (retried when parent arrives).
        - Parent known (main chain or fork tree) → index it, then compare
          cumulative work of its branch vs. the active chain from the fork
          point. Reorg if strictly greater. Either way the block is kept
          in the index so its descendants can extend it.
        """
        prev_hash = block.header.prev_block_hash

        parent = self._resolve_known_block(prev_hash)
        if parent is None:
            self._orphan_blocks.setdefault(prev_hash, []).append(block)
            return (False, "orphan — parent not found")

        # Structural sanity for fork blocks (PoW, size, merkle, tx rules).
        # Stateful checks happen during reorg application.
        is_valid, reason, _ = self._validate_fork_block(block, parent)
        if not is_valid:
            return (False, reason)

        self._index_block(block)

        # Walk from this block up to the highest ancestor that is on the
        # ACTIVE chain. That ancestor is the fork point.
        branch = [block]
        cursor = block
        while True:
            parent_hash = cursor.header.prev_block_hash
            parent_block = self._resolve_known_block(parent_hash)
            if parent_block is None:
                return (False, "broken branch")
            on_active = any(b.header.hash == parent_hash for b in self.blocks[-MAX_REORG_DEPTH:])
            if on_active:
                fork_hash = parent_hash
                break
            branch.append(parent_block)
            cursor = parent_block
            if len(branch) > MAX_REORG_DEPTH:
                return (False, "fork deeper than max reorg depth")

        # fork_index = position of fork point on the active chain
        fork_index = None
        for i in range(len(self.blocks) - 1, max(-1, len(self.blocks) - 1 - MAX_REORG_DEPTH), -1):
            if self.blocks[i].header.hash == fork_hash:
                fork_index = i
                break
        if fork_index is None:
            return (False, "fork point not on active chain")

        branch.reverse()  # oldest → newest
        depth = len(self.blocks) - 1 - fork_index  # blocks to undo
        # 2026-12-16 (Review 04 P0-3): the length shortcut is REMOVED —
        # cumulative chainwork is the sole fork-choice criterion. The old
        # gate rejected strictly-shorter branches before comparing work,
        # which excludes valid shorter-but-heavier branches (possible after
        # a difficulty drop: 10 blocks @ 13 bits outweigh 15 @ 12 bits —
        # Jaroslav Review 04 §03). Equal-length branches were already
        # compared; now every candidate is, and the reorg applies each
        # branch block with difficulty derived in the candidate-branch
        # context. Rejection reason is unchanged for genuinely lighter
        # forks; invalid branches roll back cleanly (regression-tested).
        branch_work = sum(chain_work(b.header.difficulty_target) for b in branch)
        active_work = sum(chain_work(b.header.difficulty_target)
                          for b in self.blocks[fork_index + 1:])
        if branch_work <= active_work:
            logger.info(f"Fork block stored (equal/less work): fork at {fork_index}")
            self._process_orphans_for(block.header.hash)
            return (False, "fork has less work")

        if depth > MAX_REORG_DEPTH:
            logger.warning(f"Reorg depth {depth} exceeds max {MAX_REORG_DEPTH}")
            return (False, f"reorg depth {depth} exceeds max")

        return self._reorg(fork_index, branch)

    def _validate_fork_block(self, block: Block, parent: Block) -> Tuple[bool, str, int]:
        """Structural validation for a fork block (no UTXO-state checks)."""
        # Parent height: main-chain blocks are height-keyed (_main_height);
        # fork-tree blocks carry their branch height (_fork_heights). The
        # old code scanned ONLY the main chain — a fork block whose parent
        # was another fork block fell back to the tip height, failing the
        # coinbase height commitment for every deep branch (Review 04 P0-3
        # follow-up, 2026-12-16).
        parent_height = self._main_height.get(parent.header.hash)
        if parent_height is None:
            parent_height = self._fork_heights.get(parent.header.hash)
        height = (parent_height + 1) if parent_height is not None else len(self.blocks)

        # Reuse validate_block but skip linkage vs tip and UTXO-state checks
        # by passing prev_block=None and the fork's own difficulty context.
        return validate_block(
            block=block,
            height=height,
            prev_block=None,
            utxo_set=self.utxo_set,
            current_difficulty=self.current_difficulty,
            expected_difficulty=block.header.difficulty_target,
            skip_tx_validation=True,
        )

    def _reorg(self, fork_index: int, branch: List[Block]) -> Tuple[bool, str]:
        """
        Atomically switch the active chain to `branch` (which attaches at
        fork_index + 1).

        Snapshot everything first; on any validation failure roll back to
        the snapshot and re-apply the original chain.
        """
        logger.info(f"🔄 Reorg: switching to fork at height {fork_index + 1}, "
                   f"depth={len(self.blocks) - 1 - fork_index}, "
                   f"branch={len(branch)} blocks")

        utxo_snap = self.utxo_set.snapshot()
        mem_snap = self.mempool.snapshot()
        balances_snap = dict(self.balances)
        old_blocks = list(self.blocks)
        old_undo = {h: list(u) for h, u in self._undo_log.items()}
        old_work = self._chainwork

        def rollback(reason: str) -> Tuple[bool, str]:
            self.utxo_set.restore(utxo_snap)
            self.mempool.restore(mem_snap)
            self.balances.clear()
            self.balances.update(balances_snap)
            self.blocks[:] = old_blocks
            self._main_height = {blk.header.hash: i
                                 for i, blk in enumerate(old_blocks)}
            self._undo_log.clear()
            self._undo_log.update(old_undo)
            self._chainwork = old_work
            logger.error(f"Reorg rolled back: {reason}")
            return (False, f"reorg failed: {reason}")

        # 1. Undo active-chain blocks above the fork point (tip → fork+1)
        undone_txs = []
        while len(self.blocks) - 1 > fork_index:
            b = self.blocks.pop()
            self._chainwork -= chain_work(b.header.difficulty_target)
            # no longer main-chain — keep it strongly reachable for the
            # fork tree (forks of the abandoned chain can still attach)
            self._pin_fork_block(b)
            spent = self._undo_log.pop(b.header.hash, [])
            undone_txs.extend(undo_block(b, self.utxo_set, spent))
            # Legacy balances: reverse transfer effects. v2+ coinbases are
            # credited from block data by _update_balances (address-script
            # outputs) — their credits MUST be reversed here too, or a
            # reorg keeps the abandoned chain's coinbase credits forever
            # while the new branch credits fresh ones (Review 03 §04
            # P0-3, 2026-12-15: "the rollback loop reverses transfer
            # effects but skips coinbase balance reversal"). Pure-v1
            # coinbases (sha256 scripts) are credited only by the miner
            # layer — nothing to reverse for them.
            if b.transactions:
                _cb = b.transactions[0]
                if _cb.inputs and _is_coinbase_prev(_cb.inputs[0][0]):
                    for _amount, _script in _cb.outputs:
                        if _amount <= 0:
                            continue
                        try:
                            _s = _script.decode('utf-8')
                        except (UnicodeDecodeError, ValueError):
                            continue
                        if len(_s) >= 26 and validate_address(_s):
                            self.balances[_s] = self.balances.get(_s, 0) - _amount
                            if self.balances[_s] <= 0:
                                self.balances.pop(_s, None)
            for tx in b.transactions[1:]:
                for amount, script in tx.outputs:
                    addr = self._script_to_addr(script)
                    self.balances[addr] = self.balances.get(addr, 0) - amount
                    if self.balances[addr] <= 0:
                        self.balances.pop(addr, None)
                for prev_hash, idx, _s, _p in tx.inputs:
                    u = next((x for x in spent if (x.txid, x.index) == (prev_hash, idx)), None)
                    if u is not None:
                        addr = self._script_to_addr(u.script_pubkey)
                        self.balances[addr] = self.balances.get(addr, 0) + u.amount

        # 2. Apply branch blocks in order, validating each fully
        for b in branch:
            prev = self.blocks[-1]
            height = len(self.blocks)
            expected_diff = self.get_expected_difficulty(height)
            # 2026-12-19 freeze-guard replay: branch blocks cross-validate
            # under the SAME Kolka window as sync/replay (the old exact
            # match against the active chain's derived value rejected
            # calibrated/stale-era finds — the Dec 18/19 "difficulty
            # mismatch: 14 != 10" reorg rollback). prev is the branch
            # block's real parent, so the guard-floor replay sees the
            # branch's own staleness.
            is_valid, reason, _ = validate_block(
                block=b, height=height, prev_block=prev,
                utxo_set=self.utxo_set,
                current_difficulty=self.current_difficulty,
                expected_difficulty=expected_diff,
                difficulty_bounds=(KOLKA_FLOOR, KOLKA_CEIL),
                target_block_time=self.block_time,
            )
            if not is_valid:
                return rollback(f"branch block invalid at height {height}: {reason}")

            spent_log = []
            confirmed = apply_block(b, height, self.utxo_set, spent_log,
                                    storage=self.storage)
            self._undo_log[b.header.hash] = spent_log
            self.mempool.remove_batch(confirmed)
            self._update_balances(b, height, spent_utxos=spent_log)
            self.blocks.append(b)
            self._index_main_chain(b, height)
            self._chainwork += chain_work(b.header.difficulty_target)

        # 3. Return undone txs to the mempool
        for tx in undone_txs:
            self.mempool.add(tx, self.utxo_set)

        # 4. Difficulty: chain-derived from the reorganized chain
        # (2026-12-15, Review 03 §05 — same shared function as the accept
        # path, so a reorg replay and a fresh canonical replay land on
        # identical difficulty state)
        self.current_difficulty = derive_chain_difficulty(
            self.blocks, self.retarget_period, self.block_time,
            default_bits=self._initial_difficulty)

        # QIP-0001: the receipt index describes the ACTIVE chain — rebuild
        # it from the post-reorg block list (testnet scale: full scan is
        # cheap; reorgs are rare).
        self._rebuild_receipt_index()

        logger.info(f"✅ Reorg complete — new tip at height {len(self.blocks) - 1}")
        self._process_orphans_for(self.tip.header.hash)
        return (True, "reorged")

    def _process_orphans(self):
        """Try to connect orphan blocks to the new tip."""
        self._process_orphans_for(self.tip.header.hash)

    def _process_orphans_for(self, block_hash: bytes):
        """Retry orphans waiting on the given parent hash."""
        orphans = self._orphan_blocks.pop(block_hash, [])
        for orphan in orphans:
            logger.info(f"Retrying orphan block (parent now known)")
            self.accept_block(orphan)

    @staticmethod
    def _script_to_addr(script: bytes) -> str:
        """Map a script_pubkey to a legacy balance-dict key.

        Address-keyed scripts decode to the real Qk/T address;
        anything else falls back to the hex-key form used by
        synthetic miner credits.
        """
        try:
            s = script.decode('utf-8')
            if len(s) >= 26 and validate_address(s):
                return s
        except (UnicodeDecodeError, ValueError):
            pass
        return script.hex()[:34]

    def _update_balances(self, block: Block, height: int,
                         spent_utxos: Optional[List[UTXO]] = None):
        """Update legacy balance dict (for API compatibility).

        Only processes TRANSFER transactions — coinbase rewards are
        credited by the miner (testnet.py) where the miner/dev split
        is known.

        spent_utxos: UTXOs removed by apply_block for this block
        (used to debit the senders).
        """
        spent_by_key = {(u.txid, u.index): u for u in (spent_utxos or [])}

        # v2 coinbases pay wallet addresses directly (script IS the
        # address string) — credit them from block data so balances are
        # derivable by ANY node applying the block (p2p). v1 coinbases
        # (sha256 scripts) are still credited by the producing node's dict.
        if block.transactions:
            cb = block.transactions[0]
            if cb.inputs and _is_coinbase_prev(cb.inputs[0][0]):  # coinbase marker (legacy or v3)
                for amount, script in cb.outputs:
                    if amount <= 0:
                        continue
                    try:
                        s = script.decode('utf-8')
                    except (UnicodeDecodeError, ValueError):
                        continue
                    if len(s) >= 26 and validate_address(s):
                        self.balances[s] = self.balances.get(s, 0) + amount

        for tx in block.transactions[1:]:  # skip coinbase
            # Debit spent inputs (senders)
            for prev_hash, idx, _sig, _pubkey in tx.inputs:
                u = spent_by_key.get((prev_hash, idx))
                if u is not None:
                    addr = self._script_to_addr(u.script_pubkey)
                    self.balances[addr] = self.balances.get(addr, 0) - u.amount
                    if self.balances[addr] <= 0:
                        self.balances.pop(addr, None)

            # Credit outputs (recipients)
            for amount, script in tx.outputs:
                addr = self._script_to_addr(script)
                self.balances[addr] = self.balances.get(addr, 0) + amount

    def reconcile_state_from_chain(self, from_height: int = 0):
        """Replay derived balances for blocks (from_height, tip] into the
        existing balances dict — additive, object identity preserved
        (testnet.py holds the same dict).

        Review 03 §04 P0-2: the persisted state dump is a warm-start hint;
        the canonical block list is the source of truth. A crash between a
        block append and the next state dump leaves the dump stale by
        exactly the un-dumped span — replaying that span before work is
        served repairs it. v2 coinbase credits and transfer effects are
        consensus-derivable and replayed here; v1 coinbase credits and
        faucet/synthetic mints are node-layer overlays (applied outside
        the engine) — callers choose from_height so the replay span
        contains none of them, or re-apply them afterwards. Genesis
        (height 0) is never credited by the runtime accept path.
        """
        for h in range(max(0, from_height) + 1, len(self.blocks)):
            self._update_balances(self.blocks[h], h)
        return self.balances

    def add_transaction(self, tx: Transaction) -> Tuple[bool, str]:
        """Add a transaction to the mempool — serialized under the engine
        state lock (mempool mutation races accept_block's remove_batch).

        Returns (success, reason).
        """
        with self._state_lock:
            return self._add_transaction_impl(tx)

    def _add_transaction_impl(self, tx: Transaction) -> Tuple[bool, str]:
        # height = next block height: a tx is relayable iff it would be
        # valid in the block that confirms it (spend floors are inclusive
        # at lock_until).
        return self.mempool.add(tx, self.utxo_set, height=self.height + 1)

    def build_block_template(self, miner_id: bytes,
                            miner_addr: Optional[str] = None) -> Block:
        """
        Build a block template for mining.

        Selects mempool txs, constructs coinbase, computes merkle root.
        Does NOT mine — the miner (ESP32 or simulator) finds the nonce.
        """
        height = len(self.blocks)
        prev_block = self.tip

        # Calculate reward
        miner_reward = get_miner_reward(height)

        # Select txs from mempool (height = the block being built)
        selected_txs = self.mempool.select_for_block(
            self.utxo_set, height=height)

        # Calculate total fees
        total_fees = 0
        for tx in selected_txs:
            _, fee, _, _, _ = validate_transaction(tx, self.utxo_set, height=height)
            total_fees += fee

        # Build coinbase (v2 payout when a wallet address is known)
        coinbase = Transaction.coinbase(miner_id, miner_reward + total_fees, height,
                                         payout_addr=miner_addr)

        # Build block
        header = BlockHeader(
            version=1,
            prev_block_hash=prev_block.header.hash,
            timestamp=int(time.time()),
            difficulty_target=self.get_expected_difficulty(height),
        )

        block = Block(
            header=header,
            transactions=[coinbase] + selected_txs,
        )
        block.build_header()

        return block

    def get_total_fees(self, txs: List[Transaction]) -> int:
        """Calculate total fees in a list of txs."""
        total = 0
        for tx in txs:
            _, fee, _, _, _ = validate_transaction(tx, self.utxo_set)
            total += fee
        return total
