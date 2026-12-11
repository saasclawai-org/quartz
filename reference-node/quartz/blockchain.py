"""
Quartz blockchain structures — block headers, blocks, transactions.

Mirrors the ESP32 firmware structures exactly (little-endian, packed).
"""

import hashlib
import struct
import time
from dataclasses import dataclass, field
from typing import List, Optional

# Constants — must match firmware/quartz.h
HEADER_SIZE = 80
TX_INPUT_SIZE = 129   # 32 + 1 + 64 + 32
TX_OUTPUT_SIZE = 40   # 8 + 32
BLOCK_TIME = 120
HALVING_INTERVAL = 500_000      # SUPPLY RETUNE 2026-08-16: 42 QZ × 500k × 2 = 42M cap exactly
INITIAL_REWARD = 4_200_000_000   # 42 QZ in quartz-sats — see CONSENSUS.md §4.3 (Emission) / §4.3.2 (Retune)
TOTAL_SUPPLY = 42_000_000 * 10**8
EARLY_BONUS_MINERS = 1000  # first 1000 unique PUF-registered ESP32s
EARLY_BONUS_DAYS = 30
DIFFICULTY_BITS = 20
RETARGET_PERIOD = 1

# --- Tokenomics shares ---
# EMISSION DECISION 2026-08-15 (testnet era, carried into mainnet genesis):
#   - Quantum Security Pool (5%): DROPPED from the protocol.
#   - Mesh Relayer Pool (10%): design preserved, payment DEFERRED to a future
#     hard fork that activates only when a real LoRa mesh fleet exists and
#     relay-share accounting is validated in-block (see WHITEPAPER.md §Mesh
#     Relayer Pool). Until then RELAYER_SHARE stays 0.
#   - Until the fork: 100% of emission to miners (42 QZ Era-1 base).
MINER_SHARE = 1.0        # pre-fork: miners take the full emission
RELAYER_SHARE = 0.0      # 0.10 activates at the future mesh fork
QUANTUM_SHARE = 0.0      # dropped entirely
DEV_FUND_REWARD = 0      # Dev fund killed
PUF_REWARD_MULT = 1.0    # PUF blocks get full reward
# PUF is required from block 1. No non-PUF mining. Ever.
PUF_REQUIRED_HEIGHT = 0
NON_PUF_REWARD_MULT = 0.0  # Non-PUF blocks earn nothing (always)
MAX_DIFFICULTY_CHANGE = 0.25  # Max 25% difficulty change per retarget
KEY_ROTATION_WARN_AT = 240  # Warn user at WOTS+ sig #240
KEY_ROTATION_LIMIT = 256  # Max WOTS+ sigs per address

# --- Checkpoints (prevent 51% attack on young chain) ---
# Each checkpoint is (height, block_hash_hex) — hardcoded, consensus-critical
# Updated periodically by the reference node as the chain grows
CHECKPOINTS = {
    # Genesis checkpoint will be set after first block
}


@dataclass
class BlockHeader:
    """80-byte block header (Bitcoin-compatible layout).

    miner_id is stored separately in the block body, NOT in the header,
    so the header is exactly 80 bytes for mining.
    """
    version: int = 1
    prev_block_hash: bytes = b'\x00' * 32
    merkle_root: bytes = b'\x00' * 32
    timestamp: int = 0
    difficulty_target: int = DIFFICULTY_BITS
    nonce: int = 0
    miner_id: bytes = b'\x00' * 6  # stored in block body, not in serialized header

    def serialize(self) -> bytes:
        """Serialize to exactly 80 bytes (canonical header for hashing/mining)."""
        # 4 + 32 + 32 + 4 + 4 + 4(padding) = 80
        return struct.pack(
            '<I32s32sIII',
            self.version,
            self.prev_block_hash,
            self.merkle_root,
            self.timestamp,
            self.difficulty_target,
            self.nonce & 0xFFFFFFFF,
        )

    @classmethod
    def deserialize(cls, data: bytes) -> 'BlockHeader':
        """Deserialize from 80-byte canonical header."""
        version, prev_hash, merkle, ts, diff, nonce = struct.unpack(
            '<I32s32sIII', data[:HEADER_SIZE])
        return cls(
            version=version,
            prev_block_hash=prev_hash,
            merkle_root=merkle,
            timestamp=ts,
            difficulty_target=diff,
            nonce=nonce,
        )

    @property
    def hash(self) -> bytes:
        """SHA-256 of serialized header."""
        return hashlib.sha256(self.serialize()).digest()


@dataclass
class Transaction:
    """UTXO-based transaction."""
    version: int = 1
    inputs: list = field(default_factory=list)  # [(prev_hash, output_idx, signature, pubkey)]
    outputs: list = field(default_factory=list)  # [(amount, script_pubkey)]
    locktime: int = 0
    data: bytes = b''  # Optional data carrier (up to 256 bytes for messages)

    def serialize(self) -> bytes:
        parts = [struct.pack('B', self.version)]
        parts.append(struct.pack('B', len(self.inputs)))
        for prev_hash, idx, sig, pubkey in self.inputs:
            parts.append(prev_hash + struct.pack('B', idx) + sig + pubkey)
        parts.append(struct.pack('B', len(self.outputs)))
        for amount, script in self.outputs:
            parts.append(struct.pack('<Q', amount) + script)
        parts.append(struct.pack('<I', self.locktime))
        # Data carrier (2-byte length prefix + data)
        parts.append(struct.pack('<H', len(self.data)))
        parts.append(self.data)
        return b''.join(parts)

    @property
    def txid(self) -> bytes:
        """Transaction hash."""
        return hashlib.sha256(self.serialize()).digest()

    @property
    def sighash(self) -> bytes:
        """Hash of the transaction with signature fields cleared.

        This is what signatures commit to: the whole payment (inputs,
        outputs, amounts, data) — but never the signatures themselves,
        which would be circular. Add a placeholder signature first and
        replace it after signing; the sighash stays unchanged.
        """
        parts = [struct.pack('B', self.version)]
        parts.append(struct.pack('B', len(self.inputs)))
        for prev_hash, idx, _sig, pubkey in self.inputs:
            parts.append(prev_hash + struct.pack('B', idx) + pubkey)
        parts.append(struct.pack('B', len(self.outputs)))
        for amount, script in self.outputs:
            parts.append(struct.pack('<Q', amount) + script)
        parts.append(struct.pack('<I', self.locktime))
        parts.append(struct.pack('<H', len(self.data)))
        parts.append(self.data)
        return hashlib.sha256(b''.join(parts)).digest()

    @classmethod
    def coinbase(cls, miner_id: bytes, reward: int, height: int,
             payout_addr: str = None, dev_reward: int = 0,
             dev_addr: str = None) -> 'Transaction':
        """Create a coinbase transaction.

        v2 (payout_addr set): outputs pay the miner's wallet address
        directly — script_pubkey IS the address ("Q..." ASCII). Blocks
        become self-contained: any node can derive balances from block
        data alone (what _script_to_addr expects). Optional dev-fund
        output as a second output.

        v1 (no payout_addr): legacy sha256(miner_id) script — synthetic
        fleet miners; balances credited by the producing node's dict.

        Both forms keep sum(outputs) == reward (+dev_reward), satisfying
        the consensus cap (sum <= subsidy + fees).
        """
        fake_input = (
            # Coinbase v3 (2026-12-11, per external review 01): the legacy
            # form committed only height & 0xFF — heights 256 apart collided
            # into identical TXIDs (98.4% of TXIDs were repeats) and UTXO
            # outpoints overwrote each other. v3 commits the FULL height in
            # the prev_hash slot (BIP34-style); legacy coinbases (all-zero
            # slot) remain valid history — consensus grandfathers them.
            struct.pack('>I', height) + b'\x00' * 28,
            0,
            b'\x00' * 64,
            miner_id + b'\x00' * 26,
        )
        if payout_addr:
            outputs = [(reward, payout_addr.encode('utf-8'))]
            if dev_reward > 0 and dev_addr:
                outputs.append((dev_reward, dev_addr.encode('utf-8')))
        else:
            script = hashlib.sha256(miner_id).digest()
            outputs = [(reward, script)]
        return cls(
            version=1,
            inputs=[fake_input],
            outputs=outputs,
        )


def compute_merkle_root(tx_hashes: List[bytes]) -> bytes:
    """Compute merkle root from list of transaction hashes."""
    if not tx_hashes:
        return b'\x00' * 32

    level = list(tx_hashes)
    while len(level) > 1:
        next_level = []
        for i in range(0, len(level), 2):
            left = level[i]
            right = level[i + 1] if i + 1 < len(level) else level[i]
            next_level.append(hashlib.sha256(left + right).digest())
        level = next_level

    return level[0]


def get_era(height: int) -> int:
    """Get the current mining era (1-indexed)."""
    return (height // HALVING_INTERVAL) + 1


def is_puf_required(height: int) -> bool:
    """Check if PUF attestation is mandatory at this height.

    Always True. PUF required from genesis. No exceptions.
    """
    return True


def get_block_reward(height: int, has_puf: bool = True) -> int:
    """Calculate total block reward at given height.

    PUF blocks get full reward. Non-PUF blocks get 0 (always).
    """
    # Non-PUF blocks are never accepted
    if not has_puf:
        return 0

    halvings = height // HALVING_INTERVAL
    if halvings >= 33:
        return 0

    return INITIAL_REWARD >> halvings


def split_block_reward(total_reward: int) -> tuple:
    """Split block reward: (miner, relayer_pool, quantum_pool).

    EMISSION DECISION 2026-08-15: pre-fork, miners take 100% (relayer share
    deferred to the future mesh fork, quantum share dropped). Post-fork this
    function is where the relayer activation lands.
    """
    miner = int(total_reward * MINER_SHARE)
    relayer = int(total_reward * RELAYER_SHARE)
    quantum = total_reward - miner - relayer  # remainder avoids rounding loss
    return (miner, relayer, quantum)


def get_miner_reward(height: int, has_puf: bool = True) -> int:
    """Calculate the miner's portion of the block reward.

    MINER_SHARE = 1.0 — miners take 100% of the total. The old empty-block
    penalty (10% cut after 10 consecutive empties) was a dev-fund-era
    vestige — the difference was originally the dev fund's share, and the
    dev fund was removed from the spec 2026-08. Removed 2026-12-10 after
    the reward audit showed it never fired once in 272K+ blocks.
    """
    total = get_block_reward(height, has_puf)
    miner, _, _ = split_block_reward(total)
    return miner


def get_relayer_reward(height: int, has_puf: bool = True) -> int:
    """Mesh relayer pool reward — 0 until the future mesh fork activates it."""
    total = get_block_reward(height, has_puf)
    _, relayer, _ = split_block_reward(total)
    return relayer


def get_quantum_pool_reward(height: int, has_puf: bool = True) -> int:
    """Quantum security pool reward — always 0. Pool dropped 2026-08-15."""
    total = get_block_reward(height, has_puf)
    _, _, quantum = split_block_reward(total)
    return quantum


def get_dev_fund_reward(height: int) -> int:
    """Dev fund reward — always 0. Dev fund killed."""
    return 0


def adjust_difficulty(current_target: int, actual_time: int, expected_time: int) -> int:
    """Adjust difficulty target (integer threshold) with max 25% change per retarget.

    Prevents difficulty manipulation attacks where a large miner
    raises difficulty then leaves.
    """
    if actual_time <= 0:
        actual_time = 1

    # Calculate full adjustment
    ratio = actual_time / expected_time

    # Clamp to ±25% change
    if ratio < (1 - MAX_DIFFICULTY_CHANGE):
        ratio = 1 - MAX_DIFFICULTY_CHANGE
    elif ratio > (1 + MAX_DIFFICULTY_CHANGE):
        ratio = 1 + MAX_DIFFICULTY_CHANGE

    new_target = int(current_target * ratio)

    # Ensure target stays in valid range
    if new_target < 1:
        new_target = 1

    return new_target


def retarget_difficulty_bits(current_bits: int, blocks: list,
                              target_block_time: int) -> int:
    """Calculate new difficulty bits — boundary retargeting.

    Difficulty steps in whole bits (2x each), so this policy only corrects
    when the observed median gap leaves the band the current bits represent —
    [0.5x, 2x] of target. Inside that band, holding is optimal: stepping
    overshoots the other way, and a deadband narrower than the step size
    ping-pongs (0.75/1.25 thresholds with 2x steps caused the
    burst/drought sawtooth this replaces).

    - Estimator: MEDIAN gap of the last 60 blocks, each gap capped at 4x
      target. Changed 2026-12-11 from mean to median: bursts of queued
      submissions (post-stall recovery drains, fleet simulators) corrupt a
      mean into climbing past the fleet's ceiling — observed 2026-12-10:
      the clamp-14 recovery climbed 14->20 on a stale fast-window mean and
      froze the chain twice. The median tracks the sustained rate and
      ignores burst outliers; stalls stay capped and cannot dominate the
      way they would a mean.
    - Fires every block (RETARGET_PERIOD=1): responds to hashrate jumps
      within ~10-20 blocks instead of ~37+ minutes.
    - Asymmetric steps (2026-12-11): climbs are +1 only — overshoot is the
      enemy (a climb past the fleet ceiling stalls the chain); descents
      stay -1/-2 — stalls hurt, easy difficulty doesn't.

    Bounds: integer-bits quantization keeps block time within ~[T/2, 2T]
    between bit steps; the de-quantized fractional target (phase 2, v090
    fleets) removes that band.
    """
    if len(blocks) < 2:
        return current_bits

    window = min(60, len(blocks) - 1)

    # Cap each gap at 4x target before taking the median — a single stall
    # gap (node outage, freeze) must not shift the estimator, and the
    # median already ignores burst outliers (2026-12-11: mean -> median
    # after the climb-overshoot stalls; the freeze guard is the backstop).
    gaps = [b.header.timestamp - a.header.timestamp
            for a, b in zip(blocks[-(window + 1):], blocks[-window:])]
    gap_cap = 4 * target_block_time
    capped = sorted(min(g, gap_cap) for g in gaps)
    median_gap = capped[len(capped) // 2]
    actual_time = max(median_gap, 1)
    expected_time = target_block_time

    ratio = actual_time / expected_time

    if ratio < 0.50:
        new_bits = current_bits + 1      # climb slowly — overshoot is the enemy
    elif ratio > 4.0:
        new_bits = current_bits - 2      # emergency: >4x slow
    elif ratio > 2.0:
        new_bits = current_bits - 1      # blocks too slow
    else:
        new_bits = current_bits          # within band — hold

    # Clamp to sane range
    new_bits = max(1, min(new_bits, 32))

    return new_bits


def verify_checkpoint(height: int, block_hash: bytes) -> bool:
    """Verify a block against known checkpoints.

    Checkpoints prevent 51% attacks on young chains by pinning
    specific block hashes. A reorg cannot go past a checkpoint.
    """
    if height not in CHECKPOINTS:
        return True  # No checkpoint for this height

    expected = bytes.fromhex(CHECKPOINTS[height])
    return block_hash == expected


def is_early_bonus_eligible(miner_id: bytes, known_miners: set, first_mined: dict, current_time: int) -> bool:
    """Check if a miner is eligible for the 2x early adopter bonus.

    - Must be one of the first 1000 unique PUF-registered ESP32s
    - 2x reward applies for first 30 days from their first mined block
    """
    if len(known_miners) >= EARLY_BONUS_MINERS and miner_id not in known_miners:
        return False
    if miner_id not in first_mined:
        return True  # new miner, eligible
    elapsed = current_time - first_mined[miner_id]
    return elapsed < (EARLY_BONUS_DAYS * 86400)


def needs_key_rotation(ots_index: int) -> bool:
    """Check if WOTS+ wallet should rotate to a new address.

    Warns at signature #240, hard limit at #256.
    """
    return ots_index >= KEY_ROTATION_WARN_AT


@dataclass
class Block:
    """Full block: header + miner_id + transactions."""
    header: BlockHeader
    transactions: List[Transaction] = field(default_factory=list)

    def serialize(self) -> bytes:
        """Serialize block for storage/transmission."""
        parts = [self.header.serialize()]
        parts.append(self.header.miner_id)  # 6 bytes after header
        parts.append(struct.pack('B', len(self.transactions)))
        for tx in self.transactions:
            tx_bytes = tx.serialize()
            parts.append(struct.pack('<H', len(tx_bytes)))
            parts.append(tx_bytes)
        return b''.join(parts)

    @classmethod
    def deserialize(cls, data: bytes) -> 'Block':
        header = BlockHeader.deserialize(data[:HEADER_SIZE])
        offset = HEADER_SIZE
        header.miner_id = data[offset:offset+6]
        offset += 6
        tx_count = struct.unpack('B', data[offset:offset+1])[0]
        offset += 1
        transactions = []
        for _ in range(tx_count):
            tx_len = struct.unpack('<H', data[offset:offset+2])[0]
            offset += 2
            transactions.append(Transaction())
            offset += tx_len
        return cls(header=header, transactions=transactions)

    def build_header(self) -> BlockHeader:
        """Rebuild header with correct merkle root."""
        tx_hashes = [tx.txid for tx in self.transactions]
        self.header.merkle_root = compute_merkle_root(tx_hashes)
        return self.header

    @classmethod
    def create_genesis(cls) -> 'Block':
        """Create the Quartz genesis block."""
        header = BlockHeader(
            version=1,
            prev_block_hash=b'\x00' * 32,
            timestamp=int(time.time()),
            difficulty_target=DIFFICULTY_BITS,
            nonce=0,
        )
        return cls(header=header)
