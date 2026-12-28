"""
Quartz blockchain structures — block headers, blocks, transactions.

Mirrors the ESP32 firmware structures exactly (little-endian, packed).
"""

import hashlib
import os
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
# STATUS 2026-12-28: nothing verifies this. `has_puf` is a caller-supplied flag (defaults
# True); the firmware computes an attestation but does not send it, and the live node
# ignores the field. Treat the constants below as design intent until a check exists.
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


def _retarget_difficulty_bits_count(current_bits: int, blocks: list,
                                     target_block_time: int) -> int:
    """LEGACY (demoted 2026-12-12): wall-clock block-rate estimator.

    Kept as the one-env-var rollback lane (QUARTZ_DIFF_CONTROLLER=count).

    Changed 2026-12-11 03:2x from per-gap statistics (mean, then median)
    to a BLOCK-RATE estimator. The decorative server-mining path produces
    bimodal timestamps — 0-2s queue-drain bursts interleaved with long
    real-find gaps — and no per-gap statistic is meaningful on that
    distribution: the mean chased stalls, the median chased bursts, and
    both climbed past the fleet's ceiling (14->20 on 2026-12-10, 14->18 on
    2026-12-11) before stalling the chain. The honest signal is how many
    blocks landed in the last 600s vs the target rate (600 / target time)
    — bursts and stalls both wash out over the window.

    - Bands: climb +1 when the rate exceeds 1.5x target; hold within
      [0.5x, 1.5x]; descend -1 below 0.5x and -2 below 0.25x. Climbs stay
      +1 (overshoot is the enemy); descents stay fast (stalls hurt).
    - The freeze guard (/mining/work, tip age > 10x target) remains the
      hard-stall backstop.

    DEMOTED 2026-12-12 (Jaroslav Review 02): the wall-clock window plus
    equal block weighting still amplified deviation — difficulty cascaded
    16→4 with troughs at bits 1-4 (30-60× over-target emission bursts).
    Replaced by the chain-derivable work-rate controller below; see its
    docstring for the shadow-mode evidence.
    """
    if len(blocks) < 2:
        return current_bits

    now = time.time()
    window_s = 600
    cutoff = now - window_s
    count = 0
    for b in reversed(blocks):
        if b.header.timestamp < cutoff:
            break
        count += 1
    expected_count = max(1.0, window_s / float(target_block_time))

    ratio = count / expected_count

    if ratio > 1.50:
        new_bits = current_bits + 1      # rate too fast — climb slowly
    elif ratio <= 0.25:
        new_bits = current_bits - 2      # rate collapsed — descend fast
    elif ratio < 0.50:
        new_bits = current_bits - 1      # rate too slow
    else:
        new_bits = current_bits          # within band — hold

    # Clamp to sane range
    new_bits = max(1, min(new_bits, 32))

    return new_bits


# Minimum seconds between difficulty TRANSITIONS (Review 02 §03B damping).
# Anchored on chain headers: the gap between the tip and the last block
# whose bits differ from its predecessor.
_WORKRATE_MIN_INTERVAL_S = 600
# Backward scan cap for the last-transition search (≈36h at target rate).
_WORKRATE_TRANSITION_SCAN = 4320


def _retarget_difficulty_bits_workrate(current_bits: int, blocks: list,
                                        target_block_time: int) -> int:
    """Work-rate difficulty controller — Jaroslav Review 02 §03B, promoted
    from shadow to consensus 2026-12-12 (rollout step 3, Norman-approved).

    Measures the chain's effective work rate over the last 20 MINED blocks
    (W = Σ 2^bits of those headers, T = their block-timestamp span) and
    steers toward one block per target_block_time:

        desired_bits = log2(target_block_time · W / T)

    WHY THIS ONE: the count-rule it replaces amplifies deviation (Review
    02: aggressive feedback loop, delayed feedback, insufficient damping).
    This controller ran 10.75h in shadow mode first — 1671 paired
    decisions, 96% hold, ±1 steps only, desired band [7.6, 14.8] while
    the live controller crashed to bits 1 and climbed to 19. Its
    equilibrium for the current fleet (~260 H/s combined) is
    log2(30·260) ≈ 12.9 — mid-band at the documented difficulty 13.

    CONSENSUS-GRADE PROPERTIES (report caveats addressed):
    - PURE CHAIN DATA: W, T and the min-interval anchor all come from
      block headers — no wall clock anywhere — so an independent replayer
      can reproduce every normal-operation transition from the chain alone
      (closes the 2026-12-11 replay-determinism flag for normal
      operation). The boot clamp (seed force-13) and the freeze guard
      remain documented non-determinisms; snapshot fallback bridges them.
    - EXACT INTEGER HYSTERESIS: float log2 never touches the decision
      (report caveat). With R = target_block_time·W/T: climb iff
      R > 2^(bits+3/4) ⟺ (target·W)^4 > 8·(T·2^bits)^4; descend iff
      R < 2^(bits−3/4) ⟺ 8·(target·W)^4 < (T·2^bits)^4 — the ±0.75-bit
      comparison raised to the 4th power (2^(4·3/4) = 8).
    - ±1 BIT MAX per retarget; 600s minimum interval between transitions
      (scanned on chain headers, cap 4320 blocks — deeper than the
      shadow's 21-block window so fast regimes still get the full 600s
      damp); clamp [1, 32].
    - The freeze guard (/mining/work, tip age > 10× target, −2 floor 13)
      stays the hard-stall backstop; the post-load warm-up (60 accepted
      blocks) is unchanged.
    """
    if len(blocks) < 21:
        return current_bits

    window = blocks[-21:]
    bits_seq = [b.header.difficulty_target for b in window]
    ts_seq = [b.header.timestamp for b in window]

    # Work of the 20 blocks MINED inside the window (exclude the oldest
    # header — it predates the span). Bits guarded to [1, 32].
    work = 0
    for _b in bits_seq[1:]:
        work += 1 << max(1, min(32, _b))
    span = ts_seq[-1] - ts_seq[0]
    if span <= 0:
        return current_bits

    # Minimum adjustment interval, anchored on the last difficulty
    # transition in the chain headers.
    tip_ts = ts_seq[-1]
    last_change_ts = None
    _prev_bits = None
    for _i, _blk in enumerate(reversed(blocks)):
        if _i >= _WORKRATE_TRANSITION_SCAN:
            break
        _bits = _blk.header.difficulty_target
        if _prev_bits is not None and _bits != _prev_bits:
            last_change_ts = _blk.header.timestamp
            break
        _prev_bits = _bits
    if (last_change_ts is not None
            and (tip_ts - last_change_ts) < _WORKRATE_MIN_INTERVAL_S):
        return current_bits  # inside the minimum interval — hold

    # 0.75-bit hysteresis in exact integer math (see docstring).
    _bits = max(1, min(32, current_bits))
    left = (target_block_time * work) ** 4
    right = (span * (1 << _bits)) ** 4
    if left > 8 * right:
        new_bits = _bits + 1             # rate too fast — climb slowly
    elif 8 * left < right:
        new_bits = _bits - 1             # rate too slow — one bit down
    else:
        new_bits = _bits                 # within band — hold

    return max(1, min(new_bits, 32))


def retarget_difficulty_bits(current_bits: int, blocks: list,
                              target_block_time: int) -> int:
    """Difficulty controller dispatch (2026-12-12).

    QUARTZ_DIFF_CONTROLLER selects the controller; the default is the
    chain-derivable work-rate controller (Review 02 §03B, consensus
    rollout step 3). 'count' restores the demoted 2026-12-11 wall-clock
    estimator without a redeploy — the rollback lane.
    """
    controller = (os.environ.get('QUARTZ_DIFF_CONTROLLER', 'workrate')
                  .strip().lower())
    if controller in ('count', 'count-rule', 'legacy'):
        return _retarget_difficulty_bits_count(current_bits, blocks,
                                               target_block_time)
    return _retarget_difficulty_bits_workrate(current_bits, blocks,
                                              target_block_time)


class _ChainHeadView:
    """Read-only view of blocks[0:boundary] that never materializes the
    underlying sequence (Review 03 §05 boot determinism). The controller
    needs only __len__, a 21-header slice and a ≤4320-step backward scan —
    all resolve per-item through the source sequence, so a LazyBlockList
    stays lazy (a Pi boot derives difficulty without loading the chain
    into RAM)."""

    def __init__(self, seq, boundary: int):
        self._seq = seq
        self._n = max(0, min(int(boundary), len(seq)))

    def __len__(self) -> int:
        return self._n

    def __getitem__(self, i):
        if isinstance(i, slice):
            start, stop, step = i.indices(self._n)
            return [self._seq[j] for j in range(start, stop, step or 1)]
        if i < 0:
            i += self._n
            if i < 0:
                raise IndexError(i)
        if i >= self._n:
            raise IndexError(i)
        return self._seq[i]


def derive_chain_difficulty(blocks, retarget_period: int,
                            target_block_time: int,
                            default_bits: int = 13) -> int:
    """Chain-derived current difficulty — the value the runtime would be
    holding after accepting the tip (Review 03 §05 boot determinism,
    2026-12-15).

    Replaces the boot clamp (seed force-13) and the QUARTZ_PEERS
    boot-restore: both were local-state policies an independent replayer
    could not reproduce. This recomputes difficulty purely from block
    headers, matching the engine's accept-path retarget exactly: the
    retarget fires when the ACCEPTED block's height is a retarget
    boundary, computed over the chain as it stood BEFORE that block
    appended, with the accepted block's own claimed target as the base
    bits (consensus enforces claimed == expected at accept). Between
    boundaries the value carries over.

    Used at boot (testnet.py), after accepts and after reorgs — one
    shared function, so a fresh replay and a live node land on the same
    difficulty state at every height.
    """
    if not blocks:
        return default_bits
    period = max(1, int(retarget_period))
    tip_height = len(blocks) - 1

    def _clamp(x):
        return max(1, min(32, int(x)))

    if tip_height <= 0:
        return _clamp(blocks[0].header.difficulty_target)
    boundary = tip_height - (tip_height % period)   # last boundary ≤ tip
    if boundary <= 0:
        return _clamp(blocks[0].header.difficulty_target)
    return retarget_difficulty_bits(
        blocks[boundary].header.difficulty_target,
        _ChainHeadView(blocks, boundary), target_block_time)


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
    def create_genesis(cls, timestamp=None, difficulty_target=None) -> 'Block':
        """Create the Quartz genesis block.

        VD-3 (2026-12-18): callers that care about determinism (network
        genesis) pass the PINNED timestamp + difficulty from
        quartz/params.py — two fresh boots then produce byte-identical
        genesis headers. Default args preserve the old wall-clock
        behavior for ad-hoc/test usage only.
        """
        header = BlockHeader(
            version=1,
            prev_block_hash=b'\x00' * 32,
            timestamp=int(time.time()) if timestamp is None else int(timestamp),
            difficulty_target=DIFFICULTY_BITS if difficulty_target is None else int(difficulty_target),
            nonce=0,
        )
        return cls(header=header)
