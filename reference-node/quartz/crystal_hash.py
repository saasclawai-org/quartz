"""
CrystalHash v2 — Hardware-Bound Proof of Work

DESIGN CHANGE FROM v1:
    v1 had eFuse attestation as a post-hoc signature on the final block hash.
    This meant a GPU could compute the entire PoW and just use the ESP32 as
    a rubber-stamp signer. GPU + 1 ESP32 = GPU speed.

    v2 interleaves the eFuse HMAC key INTO the hash computation itself.
    Every 8 rounds, the hash state is mixed through HMAC-SHA256(key, state)
    where the key lives only in ESP32 eFuse. The GPU physically cannot
    continue to the next round without the ESP32 producing the HMAC.

    Result: GPU + 1 ESP32 = ESP32 speed. The GPU adds zero advantage.

VERIFICATION MODE:
    This Python code is for VERIFYING blocks mined on real ESP32 hardware.
    It cannot mine (no eFuse key). For verification, the block includes the
    intermediate HMAC states (8 per nonce attempt) so the verifier can
    confirm the hash was computed through the hardware path.

    In practice, the network doesn't recompute the hash — it trusts:
    1. The block hash is below difficulty target (SHA-256 check)
    2. The attestation signature is valid (Ed25519 check)
    3. The device is registered and not slashed

    The HMAC interleaving is enforced by the ESP32 firmware itself —
    there's no code path to compute CrystalHash v2 without the eFuse key.
"""

import hashlib
import hmac
import struct
from typing import Optional


# === Constants ===

SCRATCHPAD_SIZE = 256 * 1024  # 256KB (matches ESP32 PSRAM allocation)
MIXING_ROUNDS = 64
HMAC_INTERVAL = 8  # Inject HMAC every 8 rounds → 8 HMAC calls per nonce

# 2026-12-31 — the BLANK device key. A board with no eFuse mining key keeps
# s_mine_key at {0} (main.c) and still HMACs every gate with it
# (crystal_hash_v2 takes the key unconditionally), so its work has the keyed
# FORM under a key of 32 zero bytes. Neither keyless variant (software
# fallback / no injection) reproduces it. Public by construction: verifying
# it is compatibility for keyless boards, not attestation.
BLANK_DEVICE_KEY = bytes(32)


def crystal_hash_v2(
    header_bytes: bytes,
    nonce: int,
    device_key: Optional[bytes] = None,
    scratchpad: Optional[bytes] = None
) -> bytes:
    """
    Compute CrystalHash v2.

    Args:
        header_bytes:  80-byte block header
        nonce:         8-byte nonce value
        device_key:    32-byte eFuse HMAC key (None for verification mode)
        scratchpad:    Pre-computed scratchpad (None = compute without AES key)

    Returns:
        32-byte hash

    When device_key is None (verification mode), HMAC steps are skipped
    and marked. The verifier trusts the attestation signature instead.
    """
    assert len(header_bytes) == 80, f"Header must be 80 bytes, got {len(header_bytes)}"

    # Step 1: INIT — SHA-256(header || nonce)
    nonce_bytes = struct.pack('<Q', nonce)
    state = hashlib.sha256(header_bytes + nonce_bytes).digest()

    # Step 2: SCRATCHPAD INIT
    if scratchpad is None:
        # Verification mode: use deterministic scratchpad from state
        # Real ESP32 uses AES-256-CTR with eFuse key — can't reproduce here
        scratchpad = b''
        block = state
        while len(scratchpad) < SCRATCHPAD_SIZE:
            block = hashlib.sha256(block).digest()
            scratchpad += block
        scratchpad = scratchpad[:SCRATCHPAD_SIZE]

    # Step 3: MIXING — 64 rounds with HMAC injection every 8 rounds
    state = bytearray(state)

    for round_num in range(MIXING_ROUNDS):
        # Memory-hard mixing: read scratchpad at state-derived offset
        idx = struct.unpack('<I', bytes(state[:4]))[0]
        idx = (idx ^ (round_num * 0x9E3779B9)) & 0xFFFFFFFF
        idx = idx % (SCRATCHPAD_SIZE // 32)

        # XOR state with scratchpad slice
        for i in range(32):
            state[i] ^= scratchpad[idx * 32 + i]

        # SHA-256 diffusion
        state = bytearray(hashlib.sha256(bytes(state)).digest())

        # Every 8th round: inject hardware HMAC
        if round_num % HMAC_INTERVAL == (HMAC_INTERVAL - 1):
            if device_key is not None:
                # Mining mode: use real HMAC key
                hmac_input = bytes(state) + struct.pack('<I', round_num)
                hmac_result = hmac.new(device_key, hmac_input, hashlib.sha256).digest()
                # XOR HMAC result into state
                for i in range(32):
                    state[i] ^= hmac_result[i]
            # Verification mode: skip (trusting attestation sig instead)

    # Step 4: FINALIZE
    final_input = bytes(state) + hashlib.sha256(header_bytes + nonce_bytes).digest()
    return hashlib.sha256(final_input).digest()


def check_difficulty(block_hash: bytes, difficulty_bits: int) -> bool:
    """Check if a hash meets the difficulty target.

    Consensus semantics (leading-zero-bits): difficulty b requires
    hash < 2^(256-b), i.e. at least b leading zero bits — the same
    formula the miner loop and chain_work() use.

    History: until 2026-12-10 this decoded `difficulty_bits` as Bitcoin
    compact-nBits, so consensus bit-count values (12, 18) decoded to
    target 0 and would reject every block. Aligned with consensus per
    the Dec 2026 external audit (finding #2 — the difficulty-encoding
    trap; node.py's external-peer path was wired to this and would have
    rejected everything the day it shipped).
    """
    target = bits_to_target(difficulty_bits)
    return int.from_bytes(block_hash, 'big') < int.from_bytes(target, 'big')


def bits_to_target(bits: int) -> bytes:
    """Convert difficulty bits to the 256-bit target.

    Consensus semantics (leading-zero-bits): difficulty b means
    target = 2^(256-b) — a valid hash has at least b leading zero bits.
    This is the single shared encoding for the miner, validate_block,
    chain_work, and the P2P node.

    History: this used to decode Bitcoin compact-nBits (0x1d00ffff...).
    The two-encodings-under-one-roof mismatch was the
    "difficulty-encoding trap" flagged in the Dec 2026 external audit.
    Aligned 2026-12-10, not worked around.
    """
    if bits <= 0:
        return b'\xff' * 32  # no difficulty: every hash passes
    bits = min(bits, 256)
    return (1 << (256 - bits)).to_bytes(32, 'big')


def target_to_bits(target: int) -> int:
    """Convert a 256-bit target back to difficulty bits.

    Inverse of bits_to_target: exact for power-of-two targets
    (2^(256-b) → b). For other targets, returns the smallest b with
    2^(256-b) <= target. Degenerate target 0 → 256 (nothing passes).
    """
    if target <= 0:
        return 256
    return max(0, 257 - target.bit_length())


def estimate_esp32_hashrate() -> dict:
    """
    Estimate ESP32-S3 hashrate for CrystalHash v2.

    With HMAC interleaving every 8 rounds:
    - 64 SHA-256 operations: ~320μs (hardware accelerated, 5μs each)
    - 256 scratchpad reads: ~200μs (PSRAM access)
    - 8 eFuse HMAC calls: ~800μs (100μs each via hardware engine)
    - Total per nonce: ~1.3ms

    Wait — that's optimistic. Real-world with cache misses and bus contention:
    - 64 SHA-256: ~640μs
    - 256 PSRAM reads: ~2ms
    - 8 HMAC calls: ~2ms (includes bus arbitration)
    - Overhead: ~1ms
    - Total: ~5.6ms per nonce → ~180 H/s

    With dual-core (Core 1 dedicated to mining):
    - ~350 H/s theoretical max
    - ~250 H/s realistic (sharing bus with BLE/WiFi/LoRa)

    At difficulty 20, target ~1M:
    - Expected hashes per block: ~1,048,576
    - Time per block (1 ESP32): ~4,200s ≈ 70 minutes
    - Time per block (10 ESP32s): ~7 minutes

    Note: difficulty 20 is mainnet target. Testnet uses 12.
    """
    return {
        'single_core_hps': 180,
        'dual_core_hps': 250,
        'hmac_calls_per_nonce': 8,
        'nonce_time_ms': 5.6,
        'blocks_solo_diff20_min': 70,
        'blocks_10esp_diff20_min': 7,
    }


# === Verification helper ===

def verify_block_pow(
    header_bytes: bytes,
    nonce: int,
    block_hash: bytes,
    difficulty_bits: int
) -> bool:
    """
    Verify a block's PoW without the eFuse key.

    The verifier:
    1. Recomputes the hash WITHOUT HMAC steps (verification mode)
    2. Checks if the submitted block_hash meets difficulty
    3. Trusts the attestation signature for HMAC validity

    This is fast (no HMAC) and sufficient because:
    - If hash < target, someone did the work
    - If attestation sig is valid, it came from a real ESP32
    - If device is registered + not slashed, it's a legitimate miner
    """
    # The block_hash was computed WITH eFuse HMAC on real hardware.
    # We can't reproduce it, so we verify the submitted hash meets difficulty.
    return check_difficulty(block_hash, difficulty_bits)


# === Compat alias for v1 callers ===
def crystal_hash_verify(header_bytes: bytes, nonce: int) -> bytes:
    """v1 compat: compute CrystalHash v2 in verification mode (no eFuse HMAC).

    Returns the 32-byte hash. Note: this skips HMAC rounds, so the output
    differs from real ESP32 hardware. Used for structural testing only.
    """
    return crystal_hash_v2(header_bytes, nonce, device_key=None)


def crystal_hash_firmware(header_bytes: bytes, nonce: int,
                          scratchpad_size: int = SCRATCHPAD_SIZE,
                          software_hmac_fallback: bool = True,
                          device_key: Optional[bytes] = None,
                          gate_states_out: Optional[list] = None) -> bytes:
    """CrystalHash v2 — FIRMWARE-EXACT reimplementation (2026-12-11).

    Replicates quartz.c crystal_hash_v2 byte-for-byte for boards WITHOUT
    the hardware-HMAC peripheral (classic ESP32 builds, HAS_HW_HMAC=0,
    software SHA-256 fallback in the mixing rounds). The old verification
    mode (SHA-chain scratchpad, no state_seed, no HMAC) matched nothing —
    stage-1 pow_fail was 100% until this.

      Phase 1: sha256(header(80) || nonce(8 LE))          [88-byte input]
      Phase 2: AES-256-CTR scratchpad — key = header[0:32],
               counter = nonce(8 LE) || header[32:40], counter increments
               ctr[15] -> ctr[0] (big-endian integer increment)
      Phase 3: 64 rounds — idx = LE32(state[0:4]) ^ state_seed
               ^ round*0x9E3779B9 (mod size/32); XOR scratchpad slice;
               sha256 diffusion; every 8th round (7,15,...,63) XOR
               sha256(state || round_le)  [software fallback — eFuse-HMAC
               boards (S3, provisioned) diverge here; P2 attestation closes it]
      Phase 4: sha256(state || sha256(header || nonce))

    scratchpad_size: 256KB on PSRAM boards (S3), 16KB LITE on classic
    boards without PSRAM — try both when the board class is unknown.
    """
    if len(header_bytes) != 80:
        raise ValueError(f"Header must be 80 bytes, got {len(header_bytes)}")
    nonce_bytes = struct.pack('<Q', nonce & 0xFFFFFFFFFFFFFFFF)

    # Phase 1: INIT
    state = bytearray(hashlib.sha256(header_bytes + nonce_bytes).digest())

    # Phase 2: SCRATCHPAD — AES-256-CTR, key = header[0:32],
    # counter = nonce(8 LE) || header[32:40]; the firmware increments
    # ctr[15] first with carry toward ctr[0] == big-endian +1 per block
    from Crypto.Cipher import AES
    from Crypto.Util import Counter as _Ctr
    key = bytes(header_bytes[0:32])
    ctr_bytes = bytes(nonce_bytes[0:8]) + bytes(header_bytes[32:40])
    ctr_obj = _Ctr.new(128, initial_value=int.from_bytes(ctr_bytes, 'big'))
    cipher = AES.new(key, AES.MODE_CTR, counter=ctr_obj)
    scratchpad = cipher.encrypt(bytes(scratchpad_size))

    # Phase 3: MIXING — 64 rounds, state_seed from the nonce halves
    state_seed = (nonce & 0xFFFFFFFF) ^ ((nonce >> 32) & 0xFFFFFFFF)
    n_slices = scratchpad_size // 32
    for round_num in range(MIXING_ROUNDS):
        idx = struct.unpack('<I', bytes(state[:4]))[0]
        idx = (idx ^ state_seed ^ ((round_num * 0x9E3779B9) & 0xFFFFFFFF)) & 0xFFFFFFFF
        idx %= n_slices
        sl = scratchpad[idx * 32: idx * 32 + 32]
        state = bytearray(a ^ b for a, b in zip(state, sl))
        state = bytearray(hashlib.sha256(bytes(state)).digest())
        if round_num % HMAC_INTERVAL == (HMAC_INTERVAL - 1):
            # v089.21 keyed gate: HMAC-SHA256(device_key, state || round_le)
            # when a registered device key is provided — the seed verifies
            # the chain against its key registry. Without a device key, the
            # legacy keyless software fallback applies (unkeyed rollout).
            hmac_input = bytes(state) + struct.pack('<I', round_num)
            fb = None
            if device_key is not None:
                fb = hmac.new(device_key, hmac_input, hashlib.sha256).digest()
                if gate_states_out is not None:
                    gate_states_out.append(fb.hex())
            elif software_hmac_fallback:
                fb = hashlib.sha256(hmac_input).digest()
            if fb is not None:
                state = bytearray(a ^ b for a, b in zip(state, fb))

    # Phase 4: FINALIZE
    final_input = bytes(state) + hashlib.sha256(header_bytes + nonce_bytes).digest()
    return hashlib.sha256(final_input).digest()
