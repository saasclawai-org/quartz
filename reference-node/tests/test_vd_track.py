"""
VD track tests — fork-choice correctness, peer selection, undo-log
durability (2026-12-16, Review 04 P0-2/P0-3/P1-5 implementation).

Gates (Jaroslav Review 04 §02-§04, adopted as ours):
- A valid shorter-but-heavier branch wins; a longer-lighter branch does
  not; invalid candidates never replace the active chain (P0-3).
- After a restart, a reorg across a transfer block leaves the UTXO set
  identical to a fresh canonical replay — the undo log is rebuilt from
  blocks, not trusted empty (P1-5).
- Peer selection by reported cumulative chainwork, height as fallback
  (P0-2) — peer work is a discovery hint, fork choice stays local.
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from quartz.blockchain import (
    Block, BlockHeader, Transaction, retarget_difficulty_bits,
)
from quartz.consensus import ConsensusEngine, chain_work
from quartz.crypto import public_key_to_address
from quartz.sqlite_store import SQLiteChainStore, LazyBlockList

from test_review03_p0 import (
    ADDR_A, ADDR_B, REWARD, TARGET_BITS, TS_BASE,
    mine_block, make_engine, broken_links, _mine_at,
)

SPEND_PUB = b'\x24' * 32
SPEND_ADDR = public_key_to_address(SPEND_PUB)


def make_engine_p1(store=None):
    """Engine with per-block retarget (the seed's live configuration) so
    the difficulty controller actually moves during long test chains."""
    genesis = mine_block(None, 0, 0)
    blocks = LazyBlockList(store) if store is not None else []
    blocks.append(genesis)
    engine = ConsensusEngine(blocks, {}, TARGET_BITS, retarget_period=1)
    return engine, genesis


def make_spend_block(parent, height, tag, spend_utxo, bits):
    """Coinbase + transfer block: the transfer spends `spend_utxo` (a
    coinbase output paying SPEND_ADDR) back to ADDR_A. The 64-byte
    signature is the accepted Ed25519-form (length-checked at consensus
    level — see validate_transaction's signature forms)."""
    cb = Transaction.coinbase(bytes([tag]) * 6, REWARD, height,
                              payout_addr=ADDR_B)
    tx = Transaction(version=1,
                     inputs=[(spend_utxo.txid, spend_utxo.index,
                              b'\x00' * 64, SPEND_PUB)],
                     outputs=[(spend_utxo.amount, ADDR_A.encode('utf-8'))])
    b = Block(BlockHeader(
        prev_block_hash=parent.header.hash,
        timestamp=TS_BASE + height,
        difficulty_target=bits,
    ), [cb, tx])
    b.build_header()
    while int.from_bytes(b.header.hash, 'big') >= 1 << (256 - bits):
        b.header.nonce += 1
    return b


# ---------------------------------------------------------------
# P0-3: fork choice by cumulative chainwork (length gate removed)
# ---------------------------------------------------------------

def test_fork_equal_length_decided_by_work():
    """Equal-length, equal-work fork: rejected via the work comparison;
    the candidate stays indexed so its descendants can extend it."""
    engine, genesis = make_engine()
    a1 = mine_block(genesis, 1, 1)
    ok, _ = engine.accept_block(a1)
    assert ok
    b1 = mine_block(genesis, 1, 2)
    ok, reason = engine.accept_block(b1)
    assert not ok and reason == 'fork has less work'
    assert engine._resolve_known_block(b1.header.hash) is not None
    assert len(engine.blocks) == 2 and broken_links(engine.blocks) == 0


def test_longer_lighter_branch_rejected():
    """A longer branch with less work never replaces the active chain."""
    engine, genesis = make_engine()
    for h in (1, 2):
        ok, reason = engine.accept_block(mine_block(engine.blocks[-1], h, 1))
        assert ok, reason
    b1 = mine_block(genesis, 1, 2)  # shorter branch, same per-block work
    ok, reason = engine.accept_block(b1)
    assert not ok and reason == 'fork has less work'
    assert len(engine.blocks) == 3
    assert broken_links(engine.blocks) == 0


def test_invalid_heavier_branch_rolled_back():
    """A branch that OUT-WEIGHS the active chain but carries an invalid
    block reaches the reorg (the old length gate would have skipped it)
    and is rolled back cleanly — the active chain is untouched."""
    engine, genesis = make_engine()
    a1 = mine_block(genesis, 1, 1)
    ok, _ = engine.accept_block(a1)
    assert ok
    # B1 claims difficulty 6: heavier (chain_work(6) > chain_work(4) for a
    # 1-vs-1 branch) and structurally valid (PoW meets its own claim), but
    # the claimed difficulty != the expected difficulty at its height.
    b1 = _mine_at(genesis, 1, 2, 6)
    ok, reason = engine.accept_block(b1)
    assert not ok
    assert 'branch block invalid' in reason  # reached _reorg, rolled back
    # active chain untouched
    assert len(engine.blocks) == 2
    assert engine.blocks[-1].header.hash == a1.header.hash
    assert broken_links(engine.blocks) == 0
    assert len(engine.utxo_set) == 2  # genesis + a1 coinbase
    assert engine.balances == {ADDR_A: REWARD}  # rollback restored state


def test_shorter_heavier_branch_wins():
    """Review 04 P0-3 acceptance: a valid shorter-but-heavier branch wins.

    Construction: the active chain's controller climbs (fast timestamps),
    so its tail carries high per-block work; a fork from an earlier point
    re-mines the contested heights at even higher claims valid in the
    candidate-branch context. The branch carries more cumulative work than
    the active blocks it replaces while being strictly shorter — the old
    length gate's exact rejection condition."""
    engine, genesis = make_engine_p1()  # per-block retarget (seed config)

    # Phase 1: active chain, fast timestamps — the controller climbs +1
    # bit per block once the 21-block window is full (blocks 22+ claim 5+).
    for h in range(1, 26):
        b = _mine_at(engine.blocks[-1], h, h, engine.current_difficulty)
        ok, reason = engine.accept_block(b)
        assert ok, f"active block {h}: {reason}"
    assert engine.current_difficulty > TARGET_BITS  # controller climbed
    old_len = len(engine.blocks)  # 26 (genesis + 25)
    old_tip = engine.blocks[-1].header.hash

    # Phase 2: fork branch from height 18 (fork_index=17), mined in the
    # apply-time context: expected(h) = retarget(live_current, prefix +
    # branch[:i], block_time) — exactly what get_expected_difficulty
    # computes during _reorg's apply loop (period=1 → every height is a
    # retarget boundary). Fast branch timestamps drive the controller UP
    # in the branch context, so per-block work grows along the branch.
    fork_index = 17
    sim = [engine.blocks[i] for i in range(fork_index + 1)]  # apply-time view
    cur = engine.current_difficulty
    branch = []
    for i, h in enumerate(range(fork_index + 1, fork_index + 6)):  # 5 blocks
        exp = retarget_difficulty_bits(cur, sim, 30)
        b = _mine_at(sim[-1], h, h + 10, exp)
        branch.append(b)
        sim.append(b)

    branch_work = sum(chain_work(b.header.difficulty_target) for b in branch)
    active_work = sum(chain_work(engine.blocks[i].header.difficulty_target)
                      for i in range(fork_index + 1, len(engine.blocks)))
    assert branch_work > active_work, "premise: branch must be heavier"
    assert len(branch) + fork_index < old_len - 1, "premise: branch shorter"

    # Phase 3: submit ascending — the last one triggers the winning reorg
    for b in branch:
        ok, reason = engine.accept_block(b)
    assert ok, reason

    # Shorter AND heavier: the tip height DROPPED vs the old active chain.
    assert len(engine.blocks) == fork_index + 1 + len(branch) < old_len
    assert engine.blocks[-1].header.hash == branch[-1].header.hash
    assert broken_links(engine.blocks) == 0
    assert engine.chainwork == sum(chain_work(b.header.difficulty_target)
                                   for b in engine.blocks)

    # Monetary state equals a fresh canonical replay of the winning chain
    fresh = ConsensusEngine(list(engine.blocks), {}, TARGET_BITS,
                            retarget_period=1)
    assert engine.utxo_set.snapshot().keys() == fresh.utxo_set.snapshot().keys()
    for key, u in engine.utxo_set.snapshot().items():
        f = fresh.utxo_set.snapshot()[key]
        assert (u.amount, u.script_pubkey) == (f.amount, f.script_pubkey)


# ---------------------------------------------------------------
# P1-5: undo log rebuilt from blocks — reorg after restart
# ---------------------------------------------------------------

def _build_chain_with_spend(engine):
    """genesis → C1 (coinbase pays SPEND_ADDR) → C2 (spends C1's coinbase
    output back to ADDR_A). Returns (c1, c2)."""
    c1 = mine_block(engine.blocks[-1], 1, 1, payout=SPEND_ADDR)
    ok, reason = engine.accept_block(c1)
    assert ok, reason
    utxo = engine.utxo_set.get(c1.transactions[0].txid, 0)
    assert utxo is not None and utxo.script_pubkey == SPEND_ADDR.encode('utf-8')
    c2 = make_spend_block(engine.blocks[-1], 2, 2, utxo, TARGET_BITS)
    ok, reason = engine.accept_block(c2)
    assert ok, reason
    return c1, c2


@pytest.mark.parametrize('sqlite', [False, True])
def test_reorg_after_restart_restores_spent_utxos(sqlite, tmp_path):
    """Review 04 P1-5 acceptance: restart → reorg across a transfer block
    → the UTXO set is identical to a fresh canonical replay. Without the
    undo-log rebuild the rolled-back transfer's input would be lost."""
    store = SQLiteChainStore(str(tmp_path / 'chain.db')) if sqlite else None
    try:
        engine, genesis = make_engine(store)
        c1, c2 = _build_chain_with_spend(engine)
        spent_outpoint = (c1.transactions[0].txid, 0)

        # "Restart": a fresh engine over the same blocks — the undo log
        # must come back from the chain, not stay empty.
        if sqlite:
            engine2 = ConsensusEngine(LazyBlockList(store), {}, TARGET_BITS,
                                      retarget_period=144)
        else:
            engine2 = ConsensusEngine(list(engine.blocks), {}, TARGET_BITS,
                                      retarget_period=144)
        assert engine2._undo_log.get(c2.header.hash), \
            "undo log not rebuilt from blocks at init"

        # Competing heavier branch from C1: D2 + D3 (coinbase-only).
        d2 = mine_block(c1, 2, 2)
        d3 = mine_block(d2, 3, 2)
        ok, _ = engine2.accept_block(d2)  # indexed; branch behind
        assert not ok
        ok, reason = engine2.accept_block(d3)  # completes branch → reorg
        assert ok, reason

        # The winning chain rolls back C2 — the transfer block. The spent
        # C1 coinbase output MUST be restored by the rebuilt undo log.
        assert len(engine2.blocks) == 4  # genesis, c1, d2, d3
        assert engine2.blocks[-1].header.hash == d3.header.hash
        assert broken_links(engine2.blocks) == 0
        assert engine2.utxo_set.has(*spent_outpoint), \
            "spent C1 output not restored after reorg-after-restart"
        assert len(engine2.utxo_set) == 4  # genesis + c1 + d2 + d3 coinbases

        # Full replay equivalence (the Jaroslav gate)
        fresh = ConsensusEngine(list(engine2.blocks), {}, TARGET_BITS,
                                retarget_period=144)
        assert engine2.utxo_set.snapshot().keys() == \
            fresh.utxo_set.snapshot().keys()
        for key, u in engine2.utxo_set.snapshot().items():
            f = fresh.utxo_set.snapshot()[key]
            assert (u.amount, u.script_pubkey) == (f.amount, f.script_pubkey)
    finally:
        if store:
            store.close()


def test_undo_log_rebuilt_at_init():
    """Direct: a fresh engine's undo log contains entries for every block
    that consumed inputs — deterministic from the block list."""
    engine, genesis = make_engine()
    c1 = mine_block(genesis, 1, 1, payout=SPEND_ADDR)
    ok, _ = engine.accept_block(c1)
    assert ok
    utxo = engine.utxo_set.get(c1.transactions[0].txid, 0)
    c2 = make_spend_block(engine.blocks[-1], 2, 2, utxo, TARGET_BITS)
    ok, _ = engine.accept_block(c2)
    assert ok
    # engine1 populated the log at accept time; engine2 must rebuild it
    assert engine._undo_log.get(c2.header.hash)
    engine2 = ConsensusEngine(list(engine.blocks), {}, TARGET_BITS,
                              retarget_period=144)
    assert engine2._undo_log.get(c2.header.hash) == \
        engine._undo_log.get(c2.header.hash)


# ---------------------------------------------------------------
# P0-2: chainwork tracking + chainwork-based peer selection
# ---------------------------------------------------------------

def test_chainwork_tracks_blocks():
    engine, genesis = make_engine()
    expected = chain_work(genesis.header.difficulty_target)
    assert engine.chainwork == expected
    for h in range(1, 6):
        b = mine_block(engine.blocks[-1], h, h)
        ok, _ = engine.accept_block(b)
        assert ok
        expected += chain_work(b.header.difficulty_target)
        assert engine.chainwork == expected, f"chainwork drift at {h}"
    # per-block work is monotonic in bits: 3 blocks @ 6 outweigh 5 @ 4 —
    # the shorter-but-heavier premise VD-1's fork choice enables. (A live
    # block claiming 6 on a difficulty-4 chain is INVALID — claimed bits
    # must equal the expected difficulty — so the comparison is a pure
    # function property, not an accept-path scenario.)
    assert chain_work(6) * 3 > chain_work(4) * 5


def test_pick_best_peer_chainwork():
    from testnet import pick_best_peer
    # heavier-but-shorter peer wins over a taller lighter one
    infos = [('tall', {'height': 250, 'best_hash': 'aa', 'genesis_hash': 'g1'}),
             ('heavy', {'height': 235, 'chainwork': 400, 'best_hash': 'bb',
                        'genesis_hash': 'g1'})]
    peer, height, best_hash, genesis = pick_best_peer(infos)
    assert peer == 'heavy' and height == 235 and best_hash == 'bb'
    # height fallback for peers that don't report chainwork
    infos = [('a', {'height': 250, 'genesis_hash': 'g1'}),
             ('b', {'height': 235, 'genesis_hash': 'g1'})]
    peer, height, _, _ = pick_best_peer(infos)
    assert peer == 'a' and height == 250
    # no peers answered
    assert pick_best_peer([]) == (None, -1, '', '')
    # genesis mismatch flows through (the caller's reset guard needs it)
    infos = [('x', {'height': 9, 'chainwork': 5, 'genesis_hash': 'FOREIGN'})]
    peer, _, _, genesis = pick_best_peer(infos)
    assert genesis == 'FOREIGN'
