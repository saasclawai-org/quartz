"""
QIP-0001 commit-bits tests — CALRECEIPT encode/decode, deterministic
recomputation, receipt validation, damping-from-chain semantics.
"""

import pytest
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from quartz.qip0001 import (
    MAGIC, RECEIPT_BYTES, encode_receipt, decode_receipt,
    bits_from_receipt, compute_want, validate_receipt, receipt_from_coinbase,
)
from quartz.blockchain import Block, BlockHeader, Transaction


# ============================================================
# Encode / decode roundtrip
# ============================================================

class TestEncodeDecode:
    def test_roundtrip(self):
        blob = encode_receipt(rate_hps=1732.75, window_s=42, n_active=7,
                              default_bits=14, alpha_q=200, job_bits=16)
        assert blob.startswith(MAGIC)
        assert len(blob) == RECEIPT_BYTES == 15
        r = decode_receipt(blob)
        assert r['rate_q'] == int(round(1732.75 * 256))
        assert r['window_s'] == 42
        assert r['n_active'] == 7
        assert r['default_bits'] == 14
        assert r['alpha_q'] == 200
        assert r['job_bits'] == 16

    def test_non_receipt_carrier_returns_none(self):
        assert decode_receipt(b'') is None
        assert decode_receipt(b'NAME:REGISTER|LABEL:x') is None
        assert decode_receipt(MAGIC + b'short') is None

    def test_serving_layer_parity(self):
        """The serving layer quantizes rate FIRST, then computes bits from
        the quantized value. decode(encode(rate)) must land on the same
        rate_q — the committed decision is exactly reproducible."""
        rate = 2137.123
        rate_q = int(round(rate * 256))
        blob = encode_receipt(rate, 10, 8, 14, 255, 16)
        assert decode_receipt(blob)['rate_q'] == rate_q
        # serve-time and replay-time produce identical bits
        serve_bits = bits_from_receipt(rate_q, 8, 14)
        replay_bits = bits_from_receipt(decode_receipt(blob)['rate_q'], 8, 14)
        assert serve_bits == replay_bits


# ============================================================
# Deterministic recomputation
# ============================================================

class TestRecompute:
    def test_formula(self):
        # 2^16 H/s × 30s × 4 miners = 2^16 × 120 = ~2^22.9 → 23 → clamp
        r = {'rate_q': 256 << 16, 'n_active': 4, 'default_bits': 14,
             'window_s': 10, 'alpha_q': 255, 'job_bits': 22}
        want = compute_want(r, None)
        assert want == min(14 + 8, int(round(
            __import__('math').log2((256 << 16) / 256.0 * 30 * 4))))

    def test_window_clamp(self):
        # Huge rate still clamps to default+8
        r = {'rate_q': 0xFFFFFFFF, 'n_active': 16, 'default_bits': 12}
        assert compute_want(r, None) == 20
        # Zero rate clamps to default-4
        r0 = {'rate_q': 0, 'n_active': 16, 'default_bits': 12}
        assert compute_want(r0, None) == 8

    def test_damping_step_clamp(self):
        r = {'rate_q': 0xFFFFFFFF, 'n_active': 16, 'default_bits': 12}
        # last_served 10: raw want clamps to 20, then ±1 step → 11, in window
        assert compute_want(r, 10) == 11
        # last_served None (first receipt): no damping
        assert compute_want(r, None) == 20
        # step clamp never leaves the calibration window
        assert compute_want(r, 21) == 20

    def test_lockout_scenario_recovered(self):
        """The Qtt5-class failure: an inflated stored rate must NOT survive
        being out of the damping window — the recompute is exact either way,
        so a stale rate is chain-visible (the lockout is provable on-chain)."""
        rate_q = int(round(2000.0 * 256))   # inflated EMA
        r = {'rate_q': rate_q, 'n_active': 8, 'default_bits': 14,
             'window_s': 3600, 'alpha_q': 8, 'job_bits': 19}
        want = compute_want(r, None)
        assert want == 19  # replayer reproduces the (bad) decision exactly
        # …and an honest rate at the same inputs gives different bits:
        r_honest = dict(r, rate_q=int(round(26.0 * 256)))
        # 26 H/s × 30 × 8 = 6240 → log2 ≈ 12.6 → 13 (honest, sane bits)
        assert compute_want(r_honest, None) == 13


# ============================================================
# validate_receipt
# ============================================================

def _make_block_with_receipt(receipt_blob, target_bits):
    cb = Transaction.coinbase(b'\x01' * 6, 50, 100, payout_addr='Qtt5' + 'A' * 30)
    cb.data = receipt_blob
    header = BlockHeader(version=1, prev_block_hash=b'\x11' * 32,
                         timestamp=1700000000, difficulty_target=target_bits,
                         miner_id=b'\x01' * 6)
    blk = Block(header=header, transactions=[cb])
    blk.build_header()
    return blk


class TestValidateReceipt:
    def _receipt(self, rate_hps, n_active, default_bits):
        rate_q = int(round(rate_hps * 256))
        want = bits_from_receipt(rate_q, n_active, default_bits)
        want = max(default_bits - 4, min(default_bits + 8, want))
        blob = encode_receipt(rate_hps, 60, n_active, default_bits, 255, want)
        return blob, want

    def test_valid_receipt_passes(self):
        blob, want = self._receipt(26.0, 8, 14)
        blk = _make_block_with_receipt(blob, want)
        receipt, addr = receipt_from_coinbase(blk)
        assert receipt is not None and addr.startswith('Qtt5')
        assert validate_receipt(blk, receipt, addr, None, 30) is None

    def test_damped_receipt_passes(self):
        blob, want = self._receipt(26.0, 8, 14)
        # serve-time damping from chain: last_served = want-1 → step +1 = want
        blk = _make_block_with_receipt(blob, want)
        receipt, addr = receipt_from_coinbase(blk)
        assert validate_receipt(blk, receipt, addr, want - 1, 30) is None

    def test_tampered_rate_rejected(self):
        blob, want = self._receipt(26.0, 8, 14)
        blk = _make_block_with_receipt(blob, want)
        receipt, addr = receipt_from_coinbase(blk)
        receipt['rate_q'] += 256 * 100  # claim 100 H/s more
        assert validate_receipt(blk, receipt, addr, None, 30) is not None

    def test_job_bits_mismatch_rejected(self):
        """The ratchet killer: the receipt commits WHICH template the solve
        came from — a relayed/foreign solve at different bits fails."""
        blob, want = self._receipt(26.0, 8, 14)
        blk = _make_block_with_receipt(blob, want)
        receipt, addr = receipt_from_coinbase(blk)
        receipt['job_bits'] = want + 1
        assert validate_receipt(blk, receipt, addr, None, 30) is not None

    def test_header_target_mismatch_rejected(self):
        blob, want = self._receipt(26.0, 8, 14)
        blk = _make_block_with_receipt(blob, want + 1)  # header lies
        receipt, addr = receipt_from_coinbase(blk)
        assert validate_receipt(blk, receipt, addr, None, 30) is not None
