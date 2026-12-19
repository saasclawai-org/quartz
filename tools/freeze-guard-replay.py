#!/usr/bin/env python3
"""Freeze-guard dual-node replay (2026-12-19) — acceptance gate for the
replayable-descent consensus change (Option A, Norman-approved).

Header-only replay of the REAL chain through the difficulty accept rule,
exactly as a syncing/fork-validating node evaluates it (Path A semantics:
expected = chain-derived held value, window [expected+KOLKA_FLOOR-floor,
expected+KOLKA_CEIL], post-accept held = derive_chain_difficulty).

Runs the rule twice over the same history:
  OLD rule (floor=0)  — must reproduce the observed Dec 18/19 reject class
                        (refnode "difficulty mismatch: X outside [lo, hi]")
  NEW rule (guard replay) — must accept every block that landed on the
                        seed; any failure is a finding to investigate.

Usage: python3 freeze-guard-replay.py [db_path]
"""
import sys
import time

sys.path.insert(0, '/home/nmoore/.openclaw/workspace/quartz/reference-node')

from quartz.sqlite_store import SQLiteChainStore
from quartz.blockchain import derive_chain_difficulty, RETARGET_PERIOD
from quartz.consensus import (KOLKA_FLOOR, KOLKA_CEIL,
                              max_guard_descent_bits)

DB = sys.argv[1] if len(sys.argv) > 1 else '/srv/quartz-node/testnet-data/chain.db'
BLOCK_TIME = 30   # TESTNET_BLOCK_TIME — pinned testnet profile (testnet.py:158)


class _H:
    __slots__ = ('timestamp', 'difficulty_target')

    def __init__(self, ts, bits):
        self.timestamp = ts
        self.difficulty_target = bits


class _B:
    __slots__ = ('header',)

    def __init__(self, ts, bits):
        self.header = _H(ts, bits)


def replay(blocks, use_guard):
    held = blocks[0].header.difficulty_target
    fails = []
    t0 = time.time()
    for h in range(1, len(blocks)):
        expected = held
        claimed = blocks[h].header.difficulty_target
        gap = blocks[h].header.timestamp - blocks[h - 1].header.timestamp
        floor = max_guard_descent_bits(gap, BLOCK_TIME) if use_guard else 0
        if not (expected + KOLKA_FLOOR - floor
                <= claimed <= expected + KOLKA_CEIL):
            fails.append((h, claimed, expected, gap, floor))
        # post-accept: held = derive(prefix) — exactly the engine's
        # accept_block update (period=1 → every block a boundary,
        # base = the accepted block's own claimed target)
        held = derive_chain_difficulty(blocks[:h + 1], RETARGET_PERIOD,
                                       BLOCK_TIME)
    return fails, held, time.time() - t0


def main():
    store = SQLiteChainStore(DB)
    n = store.tip_height() + 1
    blocks = [_B(b.header.timestamp, b.header.difficulty_target)
              for b in store.get_range(0, n)]
    print(f"loaded {len(blocks)} blocks (h0..h{n - 1}) from {DB}")

    old_fails, old_end, t_old = replay(blocks, use_guard=False)
    new_fails, new_end, t_new = replay(blocks, use_guard=True)

    print(f"\nOLD rule (floor=0): {len(old_fails)} failures "
          f"over h1..h{n - 1}, final held bits = {old_end} ({t_old:.1f}s)")
    for h, claimed, expected, gap, _f in old_fails:
        lo, hi = expected + KOLKA_FLOOR, expected + KOLKA_CEIL
        print(f"  h{h}: claimed {claimed} outside [{lo}, {hi}] "
              f"(expected {expected}, gap {gap}s)")

    print(f"\nNEW rule (guard replay): {len(new_fails)} failures "
          f"over h1..h{n - 1}, final held bits = {new_end} ({t_new:.1f}s)")
    for h, claimed, expected, gap, floor in new_fails[:40]:
        lo, hi = expected + KOLKA_FLOOR - floor, expected + KOLKA_CEIL
        print(f"  h{h}: claimed {claimed} outside [{lo}, {hi}] "
              f"(expected {expected}, gap {gap}s, floor {floor})")
    if len(new_fails) > 40:
        print(f"  ... and {len(new_fails) - 40} more")

    print("\nVERDICT:", end=" ")
    if not new_fails:
        print("every block that landed on the seed validates under the "
              "new rule; old-rule failures = the observed divergence")
    else:
        print(f"{len(new_fails)} landed blocks still fail the new rule — "
              "investigate before deploy")


if __name__ == '__main__':
    main()
