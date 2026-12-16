"""
Consensus integrity regression tests — 2026-12-15 (Jaroslav Review 03).

Covers the Review 03 §04 acceptance gates that the engine-level state
lock (P0-1) and the reorg coinbase-reversal fix (P0-3) close:

- Concurrent sibling submissions: exactly one active child, one reward,
  valid links — in-memory AND SQLite backends. This is the exact race
  Jaroslav reproduced: two workers validated against the same parent
  before either appended, producing a broken chain (the 25 historical
  orphans / 1,050 QZ ledger drift in the exported snapshot).
- Duplicate submission: idempotent — no extra rewards, no state drift.
- Reorg: abandoned-chain coinbase credits are reversed (legacy balances).
- Reorg: post-reorg UTXO set + balances equal a fresh canonical replay.
"""

import os
import struct
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from quartz.blockchain import Block, BlockHeader, Transaction
from quartz.consensus import ConsensusEngine
from quartz.sqlite_store import SQLiteChainStore, LazyBlockList

ADDR_A = 'R8kfauVUExPnQdKoFeFVMAFyyrSCks3BVg'
ADDR_B = 'Qq82MvBbjUwhQ3BjD7Z9Rs8XGSc1JZmWgi'
REWARD = 4_200_000_000
TARGET_BITS = 4          # difficulty bits → PoW threshold 1 << 252
TS_BASE = 1797332200     # fixed epoch so tests are deterministic


def mine_block(parent, height, tag, payout=None):
    """Coinbase-only block, payout by tag parity, difficulty TARGET_BITS.

    Parity: odd tag → ADDR_A, even tag → ADDR_B. An explicit `payout`
    overrides the parity (used by the VD-2 spend tests: the coinbase must
    pay a key whose address the test controls, so the transfer binds).
    """
    if payout is None:
        payout = ADDR_A if tag % 2 == 1 else ADDR_B
    b = Block(BlockHeader(
        prev_block_hash=parent.header.hash if parent else bytes(32),
        timestamp=TS_BASE + height,
        difficulty_target=TARGET_BITS,
    ), [Transaction.coinbase(bytes([tag]) * 6, REWARD, height,
                             payout_addr=payout)])
    b.build_header()
    while int.from_bytes(b.header.hash, 'big') >= 1 << 252:
        b.header.nonce += 1
    return b


def make_engine(store=None):
    genesis = mine_block(None, 0, 0)
    blocks = LazyBlockList(store) if store is not None else []
    blocks.append(genesis)
    engine = ConsensusEngine(blocks, {}, TARGET_BITS, retarget_period=144)
    return engine, genesis


def broken_links(blocks):
    return sum(blocks[i].header.prev_block_hash != blocks[i - 1].header.hash
               for i in range(1, len(blocks)))


# ---------------------------------------------------------------
# Gate: concurrent sibling submissions (Review 03 §04 P0-1)
# ---------------------------------------------------------------

@pytest.mark.parametrize('sqlite', [False, True])
def test_concurrent_sibling_race(sqlite, tmp_path):
    store = SQLiteChainStore(str(tmp_path / 'chain.db')) if sqlite else None
    try:
        engine, genesis = make_engine(store)
        a = mine_block(genesis, 1, 1)
        b = mine_block(genesis, 1, 2)
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(engine.accept_block, [a, b]))
        accepted = [reason for ok, reason in results if ok]
        rejected = [reason for ok, reason in results if not ok]
        assert len(accepted) == 1  # exactly one active child
        assert all(reason == 'fork has less work' for reason in rejected)
        assert len(engine.blocks) == 2
        assert broken_links(engine.blocks) == 0
        assert len(engine.utxo_set) == 2   # genesis + winner coinbase
        assert sum(engine.balances.values()) == REWARD  # exactly one reward
    finally:
        if store:
            store.close()


# ---------------------------------------------------------------
# Gate: same candidate repeated / mesh relays (idempotency)
# ---------------------------------------------------------------

def test_duplicate_submission_idempotent():
    engine, genesis = make_engine()
    a = mine_block(genesis, 1, 1)
    ok, _ = engine.accept_block(a)
    assert ok
    # Sequential replay of the SAME candidate: the tip has moved, so it
    # lands in the fork path and must be rejected without side effects.
    ok2, _ = engine.accept_block(a)
    assert not ok2
    assert len(engine.blocks) == 2
    assert broken_links(engine.blocks) == 0
    assert len(engine.utxo_set) == 2
    assert sum(engine.balances.values()) == REWARD  # still one reward

    # Concurrent relays of the same object
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(engine.accept_block, [a, a]))
    assert all(not ok for ok, _ in results)
    assert sum(engine.balances.values()) == REWARD
    assert len(engine.utxo_set) == 2
    assert broken_links(engine.blocks) == 0


# ---------------------------------------------------------------
# Gate: reorg coinbase reversal (Review 03 §04 P0-3 regression)
# ---------------------------------------------------------------

def test_reorg_reverses_coinbase_credits():
    engine, genesis = make_engine()
    # Active chain: genesis + a1 (coinbase pays ADDR_A)
    a1 = mine_block(genesis, 1, 1)
    ok, _ = engine.accept_block(a1)
    assert ok
    assert engine.balances.get(ADDR_A) == REWARD

    # Competing branch with more cumulative work: b1 + b2 (both pay ADDR_B)
    b1 = mine_block(genesis, 1, 2)
    b2 = mine_block(b1, 2, 2)
    ok1, _ = engine.accept_block(b1)        # branch shorter → indexed only
    assert not ok1
    ok2, reason2 = engine.accept_block(b2)  # completes branch → reorg
    assert ok2, reason2

    assert len(engine.blocks) == 3
    assert broken_links(engine.blocks) == 0
    assert engine.blocks[-1].header.hash == b2.header.hash

    # ADDR_A's abandoned coinbase credit REVERSED; ADDR_B credited twice
    assert ADDR_A not in engine.balances
    assert engine.balances.get(ADDR_B) == 2 * REWARD
    assert sum(engine.balances.values()) == 2 * REWARD
    assert len(engine.utxo_set) == 3  # genesis + b1 + b2 coinbases


# ---------------------------------------------------------------
# Gate: higher-work fork → state equals fresh canonical replay
# ---------------------------------------------------------------

def test_reorg_state_equals_fresh_replay():
    engine, genesis = make_engine()
    a1 = mine_block(genesis, 1, 1)
    ok, _ = engine.accept_block(a1)
    assert ok
    b1 = mine_block(genesis, 1, 2)
    b2 = mine_block(b1, 2, 2)
    engine.accept_block(b1)
    ok2, _ = engine.accept_block(b2)
    assert ok2

    # Fresh engine over the same block list (independent reconstruction)
    fresh = ConsensusEngine(list(engine.blocks), {}, TARGET_BITS,
                            retarget_period=144)
    assert engine.utxo_set.snapshot().keys() == fresh.utxo_set.snapshot().keys()
    for key, utxo in engine.utxo_set.snapshot().items():
        f = fresh.utxo_set.snapshot()[key]
        assert (utxo.amount, utxo.script_pubkey) == (f.amount, f.script_pubkey)

    # Legacy balances replayed fresh (coinbase-only chain: no senders).
    # Genesis is skipped on BOTH sides: the live engine never credits it
    # (genesis is appended before the engine exists), so a faithful
    # comparison replays heights 1..tip only.
    for h, blk in enumerate(fresh.blocks):
        if h == 0:
            continue
        fresh._update_balances(blk, h)
    assert engine.balances == fresh.balances
