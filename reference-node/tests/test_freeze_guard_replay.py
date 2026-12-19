"""
Freeze-guard replay (2026-12-19): the seed's emergency stall descent
becomes acceptable on every validating node when it is replayable from
headers — completing the Review 03 §05 "chain-visible descent" design
with the matching accept-side rule.

Divergence being fixed: the seed's freeze_guard_next_bits legitimately
descends below the chain-derived expected while the tip is stale, but
the old accept rule (Kolka window [expected-4, expected+8] on
sync/replay; EXACT match on the reorg apply path) rejected every
guard-descended block → refnode reject→resync churn and the Dec 18/19
reorg rollback "difficulty mismatch: 14 != 10".

Covers:
- max_guard_descent_bits math (threshold, −1 bit/min pace, +1 serve-race
  slack, MAX_DESCENT cap)
- Path A (tip extension): replayable descent accepted, deeper-than-
  replayable rejected, §05 boot/live invariant still holds
- the override (exact-match) path does NOT widen — seed submit semantics
- reorg apply cross-validates branch blocks under the same window (the
  "14 != 10" regression), and still rolls back non-replayable claims
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from quartz.blockchain import (
    Block, BlockHeader, Transaction, derive_chain_difficulty,
)
from quartz.consensus import (
    ConsensusEngine,
    KOLKA_FLOOR, KOLKA_CEIL,
    FREEZE_GUARD_STALL_MULTIPLE, FREEZE_GUARD_MIN_INTERVAL_S,
    FREEZE_GUARD_MAX_DESCENT_BITS, max_guard_descent_bits,
)

# reuse the harness pieces from the integrity suite
from test_consensus_integrity import (
    ADDR_A, ADDR_B, REWARD, TS_BASE,
)

BLOCK_TIME = 30          # testnet profile — matches the seed guard runtime
THRESHOLD = FREEZE_GUARD_STALL_MULTIPLE * BLOCK_TIME   # 300 s
BASE_BITS = 8            # test engines hold 8 bits (genesis-claimed)


def _mine(parent, height, tag, bits, ts):
    """Coinbase-only block at an explicit claimed difficulty + timestamp
    (mine_block pattern, with timestamp control for stale-gap tests)."""
    b = Block(BlockHeader(
        prev_block_hash=parent.header.hash if parent else bytes(32),
        timestamp=ts,
        difficulty_target=bits,
    ), [Transaction.coinbase(bytes([tag]) * 6, REWARD, height,
                             payout_addr=ADDR_A if tag % 2 else ADDR_B)])
    b.build_header()
    while int.from_bytes(b.header.hash, 'big') >= 1 << (256 - bits):
        b.header.nonce += 1
    return b


def _engine(bits=BASE_BITS):
    """Engine whose genesis claims `bits`; retarget_period=144 keeps
    every test height off the boundary, so current_difficulty stays at
    the genesis-claimed value (derive returns it at boundary 0)."""
    genesis = _mine(None, 0, 0, bits, TS_BASE)
    eng = ConsensusEngine([genesis], {}, bits, retarget_period=144)
    return eng, genesis


# ---------------------------------------------------------------
# replay math
# ---------------------------------------------------------------

def test_max_guard_descent_bits_math():
    assert max_guard_descent_bits(0, BLOCK_TIME) == 0
    assert max_guard_descent_bits(THRESHOLD, BLOCK_TIME) == 0      # not yet stale
    assert max_guard_descent_bits(THRESHOLD + 1, BLOCK_TIME) == 1  # serve-race slack
    assert max_guard_descent_bits(THRESHOLD + 60, BLOCK_TIME) == 2
    assert max_guard_descent_bits(THRESHOLD + 119, BLOCK_TIME) == 2
    assert max_guard_descent_bits(THRESHOLD + 120, BLOCK_TIME) == 3
    # cap bounds timestamp inflation
    assert (max_guard_descent_bits(THRESHOLD + 60 * 500, BLOCK_TIME)
            == FREEZE_GUARD_MAX_DESCENT_BITS)


# ---------------------------------------------------------------
# Path A: tip extension (sync/replay semantics, Kolka window)
# ---------------------------------------------------------------

def test_path_a_accepts_replayable_descent():
    eng, genesis = _engine()
    tip = genesis
    for h in (1, 2):
        b = _mine(tip, h, h, BASE_BITS, TS_BASE + h * BLOCK_TIME)
        ok, reason = eng.accept_block(b)
        assert ok, reason
        tip = b

    # 6 bits below expected with a stale gap: outside the OLD window
    # (8-4=4) but inside the replayable guard floor (gap 720 s → 8 bits).
    stale_ts = tip.header.timestamp + THRESHOLD + 60 * 7
    d = _mine(tip, 3, 3, 3, stale_ts)
    assert 3 < BASE_BITS - 4   # pre-fix Kolka floor (−4): born invalid then
    ok, reason = eng.accept_block(d)
    assert ok, f"replayable descent rejected: {reason}"

    # §05 invariant extends to guard-descended tips: boot == live
    assert eng.current_difficulty == derive_chain_difficulty(
        eng.blocks, eng.retarget_period, eng.block_time,
        default_bits=BASE_BITS)


def test_path_a_rejects_non_replayable_descent():
    eng, genesis = _engine(bits=12)
    b = _mine(genesis, 1, 1, 12, TS_BASE + BLOCK_TIME)
    ok, reason = eng.accept_block(b)
    assert ok, reason

    # 9 bits below expected with a NORMAL gap — deeper than any replayable
    # descent or calibration delta: the window must not open an
    # unconditional hole.
    d = _mine(b, 2, 2, 3, b.header.timestamp + BLOCK_TIME)
    ok, reason = eng.accept_block(d)
    assert not ok
    assert "outside [4, 20]" in reason


def test_override_exact_path_does_not_widen():
    """Seed submit path: exact served-bits match, regardless of gap — the
    seed's own runtime already reflects the descent, so widening there
    would loosen the header-vs-served check for nothing."""
    eng, genesis = _engine()
    d = _mine(genesis, 1, 1, 3, TS_BASE + THRESHOLD + 60 * 7)
    ok, reason = eng.accept_block(d, expected_difficulty=BASE_BITS)
    assert not ok
    assert "3 != 8" in reason


# ---------------------------------------------------------------
# reorg apply path (the "difficulty mismatch: 14 != 10" regression)
# ---------------------------------------------------------------

def _main_chain_with_heavy_tail():
    """Engine + main chain: h1-3 at 8 bits, h4-6 at 10 bits (tail work
    3×2^10 — heavy enough that a light branch must accumulate several
    blocks before out-working it, forcing the multi-block _reorg apply
    loop). Returns (eng, genesis, main_tip, fork_block)."""
    eng, genesis = _engine()
    tip = genesis
    ts = TS_BASE
    for h, bits in ((1, BASE_BITS), (2, BASE_BITS), (3, BASE_BITS),
                    (4, 10), (5, 10), (6, 10)):
        ts += BLOCK_TIME
        b = _mine(tip, h, h, bits, ts)
        ok, reason = eng.accept_block(b)
        assert ok, reason
        tip = b
    return eng, genesis, tip, eng.blocks[3]


def test_reorg_applies_guard_descended_branch():
    eng, genesis, main_tip, fork = _main_chain_with_heavy_tail()

    # Branch off h3: A(8) light → indexed, no reorg ("fork has less work");
    # B claims 3 with a STALE gap — the guard-descended claim, 5 bits below
    # expected and below the bare Kolka floor; C/D/E at 10 bits push the
    # branch's cumulative work past the main tail (256+8+3×1024 > 3×1024).
    a = _mine(fork, 4, 11, BASE_BITS, fork.header.timestamp + BLOCK_TIME)
    ok, reason = eng.accept_block(a)
    assert not ok and "less work" in reason      # indexed, main tip intact
    assert eng.blocks[-1].header.hash == main_tip.header.hash

    b_blk = _mine(a, 5, 12, 3, a.header.timestamp + THRESHOLD + 60 * 7)
    ok, reason = eng.accept_block(b_blk)
    assert not ok and "less work" in reason      # still lighter cumulatively

    cursor, ts = b_blk, b_blk.header.timestamp
    for h, tag in ((6, 13), (7, 14), (8, 15)):
        ts += BLOCK_TIME
        c = _mine(cursor, h, tag, 10, ts)
        ok, reason = eng.accept_block(c)
        assert ok or "less work" in reason       # indexed until work flips
        cursor = c

    # The final block flips cumulative work → reorg applies ALL branch
    # blocks through the widened window. The old rule died here with
    # "difficulty mismatch: 3 != 8" (exact branch, no bounds, no floor).
    assert eng.blocks[-1].header.hash == cursor.header.hash
    assert len(eng.blocks) == 9                  # genesis + 3 main + 5 branch
    assert eng.blocks[5].header.difficulty_target == 3   # descended claim live
    assert eng.current_difficulty == derive_chain_difficulty(
        eng.blocks, eng.retarget_period, eng.block_time,
        default_bits=BASE_BITS)


def test_reorg_rejects_non_replayable_descent_and_restores():
    """Main chain at 12 bits (Kolka floor binds at 4): a branch block that
    claims 3 with a NORMAL gap is not replayable — the reorg must roll
    back cleanly and restore the main chain."""
    eng, genesis = _engine(bits=12)
    tip, ts = genesis, TS_BASE
    for h in (1, 2, 3):
        ts += BLOCK_TIME
        b = _mine(tip, h, h, 12, ts)
        ok, reason = eng.accept_block(b)
        assert ok, reason
        tip = b
    main_tip = tip
    fork = eng.blocks[2]                     # h2

    a = _mine(fork, 3, 11, 10, fork.header.timestamp + BLOCK_TIME)
    ok, _ = eng.accept_block(a)              # indexed ("fork has less work")
    assert not ok
    b_blk = _mine(a, 4, 12, 3, a.header.timestamp + BLOCK_TIME)
    ok, _ = eng.accept_block(b_blk)
    assert not ok

    cursor, ts = b_blk, b_blk.header.timestamp
    for h, tag in ((5, 13), (6, 14), (7, 15)):
        ts += BLOCK_TIME
        c = _mine(cursor, h, tag, 10, ts)
        ok, reason = eng.accept_block(c)
        cursor = c

    # Branch work 2^10+2^3+3×2^10 = 4104 > main tail 2^12 = 4096 → reorg
    # fires; the apply loop hits the non-replayable claim at height 4.
    assert not ok
    assert "branch block invalid" in reason
    assert "outside [4, 20]" in reason
    # main chain restored
    assert len(eng.blocks) == 4              # genesis + h1 + h2 + h3
    assert eng.blocks[-1].header.hash == main_tip.header.hash
