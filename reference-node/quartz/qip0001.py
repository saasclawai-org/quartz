"""QIP-0001: Commit-Bits — verifiable per-miner difficulty calibration.

Each calibrated block commits a CALRECEIPT in its coinbase data carrier
(merkle-bound via the txid → header): the exact inputs the seed used to
choose the block's difficulty. Consensus validates the header's
difficulty_target against a deterministic recomputation from those
committed inputs, with the damping state (last_served) read from the
miner's PRIOR RECEIPT on-chain — never runtime state.

Receipt layout (magic + 12 bytes, 16 total inside the ≤256B carrier):

    CAL1 | rate_q   u32  # measured rate, fixed-point (H/s × 256)
         | window_s u16  # solve-time window the EMA covers
         | n_active u16  # active miners used for T_miner
         | default_b u8  # chain difficulty at serve time
         | alpha_q  u8   # last EMA update weight ×255 (informational)
         | job_bits u8   # bits of the solved job (== header target)

Determinism contract (the replayer's rule — see validate_receipt):

    T_miner = BLOCK_TIME × n_active
    want    = round(log2((rate_q/256) × T_miner))
    want    = clamp(want, default_bits−4, default_bits+8)
    want    = clamp(want, last_served−1, last_served+1)  # if last_served
    header.difficulty_target == want   (and == job_bits)

The SERVER must compute its served bits through encode_receipt()'s
quantization (rate → rate_q FIRST, then log2) so both sides run the same
float ops on the same integers.
"""

import math
import struct

MAGIC = b'CAL1'
BODY = struct.Struct('<IHHBBB')      # rate_q, window_s, n_active, default, alpha, job
RECEIPT_BYTES = len(MAGIC) + BODY.size   # 16

# Clamps — must mirror the serving layer's CALIB_* constants.
DELTA_FLOOR = -4
DELTA_CEIL = 8
MAX_STEP = 1


def encode_receipt(rate_hps: float, window_s: int, n_active: int,
                   default_bits: int, alpha_q: int, job_bits: int) -> bytes:
    """Encode a calibration receipt. rate_hps is quantized FIRST — the
    serving layer must derive its bits from the quantized value (see
    bits_from_receipt) so the committed decision is exactly reproducible."""
    rate_q = max(0, min(0xFFFFFFFF, int(round(rate_hps * 256))))
    return (MAGIC + BODY.pack(
        rate_q,
        max(0, min(0xFFFF, int(window_s))),
        max(0, min(0xFFFF, int(n_active))),
        max(0, min(0xFF, int(default_bits))),
        max(0, min(0xFF, int(alpha_q))),
        max(0, min(0xFF, int(job_bits))),
    ))


def decode_receipt(data: bytes):
    """Decode a coinbase data carrier. Returns dict or None when the
    carrier is not a CALRECEIPT (grandfathered blocks stay valid)."""
    if not data or not data.startswith(MAGIC) or len(data) != RECEIPT_BYTES:
        return None
    rate_q, window_s, n_active, default_bits, alpha_q, job_bits = \
        BODY.unpack(data[len(MAGIC):])
    return {
        'rate_q': rate_q,
        'rate_hps': rate_q / 256.0,
        'window_s': window_s,
        'n_active': n_active,
        'default_bits': default_bits,
        'alpha_q': alpha_q,
        'job_bits': job_bits,
    }


def bits_from_receipt(rate_q: int, n_active: int, default_bits: int,
                      block_time_s: int = 30) -> int:
    """Deterministic pre-clamp bits from committed inputs. The serving
    layer calls this with the QUANTIZED rate so serve-time == replay."""
    t_miner = block_time_s * max(2, int(n_active))
    return int(round(math.log2(max((rate_q / 256.0) * t_miner, 0.1))))


def compute_want(receipt: dict, last_served, block_time_s: int = 30) -> int:
    """Full deterministic recomputation — the replayer's rule (QIP-0001 §4)."""
    want = bits_from_receipt(receipt['rate_q'], receipt['n_active'],
                             receipt['default_bits'], block_time_s)
    want = max(receipt['default_bits'] + DELTA_FLOOR,
               min(receipt['default_bits'] + DELTA_CEIL, want))
    if last_served is not None:
        want = max(last_served - MAX_STEP, min(last_served + MAX_STEP, want))
        want = max(receipt['default_bits'] + DELTA_FLOOR,
                   min(receipt['default_bits'] + DELTA_CEIL, want))
    return want


def receipt_from_coinbase(block):
    """Extract (receipt, payout_addr) from a block's coinbase, or (None, None).
    Payout addr = the v2 coinbase's first output script (ASCII 'Q...' address).
    """
    try:
        cb = block.transactions[0]
    except (IndexError, AttributeError):
        return None, None
    receipt = decode_receipt(cb.data)
    if receipt is None:
        return None, None
    addr = None
    try:
        script = cb.outputs[0][1]
        if isinstance(script, bytes) and script.startswith(b'Q'):
            addr = script.decode('utf-8', 'ignore')
    except (IndexError, AttributeError):
        pass
    return receipt, addr


def validate_receipt(block, receipt, addr, last_served,
                     block_time_s: int = 30):
    """The consensus rule. Returns None (valid) or a rejection reason.

    Checks:
      1. job_bits == header difficulty_target (the receipt commits WHICH
         template the solve came from — own-solve-only).
      2. header difficulty_target == deterministic recomputation from the
         committed inputs + the miner's prior on-chain receipt (damping).
    """
    target = block.header.difficulty_target
    if receipt['job_bits'] != target:
        return (f"calreceipt job_bits {receipt['job_bits']} != header "
                f"target {target} — solve not from the committed template")
    want = compute_want(receipt, last_served, block_time_s)
    if want != target:
        return (f"calreceipt recompute {want} != header target {target} "
                f"(rate_q={receipt['rate_q']} n_active={receipt['n_active']} "
                f"default={receipt['default_bits']} last_served={last_served})")
    return None
