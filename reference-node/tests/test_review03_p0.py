"""
Review 03 P0 follow-ups — controller determinism, persistence integrity,
timestamp bounds, freeze guard, state reconciliation (2026-12-15).

Covers the Review 03 §04/§05 items beyond the engine race:
- Boot/accept/reorg difficulty all route through one chain-derived
  function — restart equivalence, no local-state dependence.
- sqlite chain verification detects a tampered header row (parent-link).
- Timestamps are chain-relative (bounded behind the parent + 2 h ahead).
- The freeze guard is a specified, fixed-step, testable rule.
- balances reconcile repairs a crash-missed dump span (additive).
- dump/load round-trips the balances_height anchor.
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from quartz.blockchain import (
    Block, BlockHeader, Transaction, derive_chain_difficulty,
)
from quartz.consensus import ConsensusEngine
from quartz.sqlite_store import SQLiteChainStore, LazyBlockList
from testnet import freeze_guard_next_bits

# reuse the harness pieces from the integrity suite
from test_consensus_integrity import (
    ADDR_A, ADDR_B, REWARD, TARGET_BITS, TS_BASE,
    mine_block, make_engine, broken_links,
)


def _mine_at(parent, height, tag, bits):
    """mine_block adapted to an arbitrary claimed difficulty (the engine's
    current expectation)."""
    b = mine_block(parent, height, tag)
    b.header.difficulty_target = bits
    b.build_header()
    while int.from_bytes(b.header.hash, 'big') >= 1 << (256 - bits):
        b.header.nonce += 1
    return b


# ---------------------------------------------------------------
# §05: difficulty is chain-derived at every height (boot == live)
# ---------------------------------------------------------------

def test_difficulty_chain_derived_invariant():
    """After every accept, the engine's difficulty equals the chain-derived
    value — a fresh boot over the same headers lands on the same bits."""
    engine, genesis = make_engine()
    for h in range(1, 150):
        b = _mine_at(engine.blocks[-1], h, h, engine.current_difficulty)
        ok, reason = engine.accept_block(b)
        assert ok, reason
        assert engine.current_difficulty == derive_chain_difficulty(
            engine.blocks, engine.retarget_period, engine.block_time,
            default_bits=TARGET_BITS), f"divergence at height {h}"


def test_restart_difficulty_equivalence_sqlite(tmp_path):
    """A fresh boot over the same stored chain derives the difficulty the
    live engine held — no local-state dependence (Review 03 §05)."""
    store = SQLiteChainStore(str(tmp_path / 'chain.db'))
    try:
        live, genesis = make_engine(store)
        for h in range(1, 8):
            b = _mine_at(live.blocks[-1], h, h, live.current_difficulty)
            ok, _ = live.accept_block(b)
            assert ok
        live_diff = live.current_difficulty
        # fresh boot: same store, fresh engine, difficulty from derive
        booted = ConsensusEngine(LazyBlockList(store), {}, TARGET_BITS,
                                 retarget_period=144)
        boot_diff = derive_chain_difficulty(
            booted.blocks, 144, 30, default_bits=TARGET_BITS)
        assert boot_diff == live_diff
    finally:
        store.close()


# ---------------------------------------------------------------
# §05: the freeze guard is a specified, fixed-step rule
# ---------------------------------------------------------------

def test_freeze_guard_rule():
    now = 1_000_000
    assert freeze_guard_next_bits(16, now - 400, now, 30, 0) == 15    # stall → −1
    assert freeze_guard_next_bits(16, now - 299, now, 30, 0) is None  # not stalled
    assert freeze_guard_next_bits(16, now - 400, now, 30, now - 10) is None  # rate-limited
    assert freeze_guard_next_bits(1, now - 400, now, 30, 0) is None   # floor
    assert freeze_guard_next_bits(16, now - 400, now, 30, now - 60) == 15    # 60 s elapsed
    assert freeze_guard_next_bits(16, now - 400, now, 30, now - 59) is None  # not yet
    assert freeze_guard_next_bits(16, now - 400, now, 30, now - 3600) == 15  # stale timer
    assert freeze_guard_next_bits(16, now - 400, now, 30, now + 5) is None   # future stamp = rate-limited


# ---------------------------------------------------------------
# §05: chain-relative timestamp bounds
# ---------------------------------------------------------------

def test_timestamp_chain_relative_bounds():
    """Headers >120 s behind the parent are rejected; modest skew lands."""
    engine, genesis = make_engine()
    a1 = mine_block(genesis, 1, 1)
    ok, _ = engine.accept_block(a1)
    assert ok

    # 600 s BEHIND its parent → rejected
    b = mine_block(a1, 2, 2)
    b.header.timestamp = (TS_BASE + 1) - 600
    b.build_header()
    while int.from_bytes(b.header.hash, 'big') >= 1 << 252:
        b.header.nonce += 1
    ok, reason = engine.accept_block(b)
    assert not ok
    assert 'timestamp too far behind parent' in reason

    # 60 s behind the parent → within skew, accepted
    c = mine_block(a1, 2, 2)
    c.header.timestamp = (TS_BASE + 1) - 60
    c.build_header()
    while int.from_bytes(c.header.hash, 'big') >= 1 << 252:
        c.header.nonce += 1
    ok, reason = engine.accept_block(c)
    assert ok, reason


# ---------------------------------------------------------------
# §04 P0-2: integrity verification refuses a tampered chain
# ---------------------------------------------------------------

def test_sqlite_integrity_detects_tampered_header(tmp_path):
    store = SQLiteChainStore(str(tmp_path / 'chain.db'))
    try:
        engine, genesis = make_engine(store)
        b1 = mine_block(genesis, 1, 1)
        ok, _ = engine.accept_block(b1)
        assert ok
        assert store.verify_chain_integrity() == []
        # tamper: overwrite row 1's header blob with zeros
        with store._lock:
            store._conn.execute(
                "UPDATE blocks SET header = ? WHERE height = 1",
                (b'\x00' * 80,))
        breaches = store.verify_chain_integrity()
        assert breaches and breaches[0]['kind'] == 'parent-link'
    finally:
        store.close()


# ---------------------------------------------------------------
# §04 P0-2: balances reconcile repairs a crash-missed dump span
# ---------------------------------------------------------------

def test_reconcile_repairs_crash_missed_span():
    engine, genesis = make_engine()
    a1 = mine_block(genesis, 1, 1)   # tag 1 → ADDR_A
    ok, _ = engine.accept_block(a1)
    assert ok
    a2 = mine_block(a1, 2, 1)        # tag 1 → ADDR_A again
    ok, _ = engine.accept_block(a2)
    assert ok
    expected = dict(engine.balances)
    assert expected == {ADDR_A: 2 * REWARD}

    # simulate a crash between the dump (at height 1) and block 2:
    # drop block 2's credit from the balances mirror
    engine.balances[ADDR_A] -= REWARD
    assert engine.balances != expected

    # reconcile the missed span (from_height=1 → replay block 2)
    engine.reconcile_state_from_chain(from_height=1)
    assert engine.balances == expected


def test_dump_load_balances_height_anchor(tmp_path):
    store = SQLiteChainStore(str(tmp_path / 'chain.db'))
    try:
        store.dump_state({'Qx': 100}, [], 13, [], [], [], chain_height=42)
        st = store.load_state()
        assert st['balances_height'] == 42
        assert st['balances'] == {'Qx': 100}
        # legacy DB without the anchor → None (reconcile skipped, logged)
        with store._lock:
            store._conn.execute("DELETE FROM meta WHERE key = 'balances_height'")
        st = store.load_state()
        assert st['balances_height'] is None
    finally:
        store.close()
