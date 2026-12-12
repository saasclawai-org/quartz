"""Tests for difficulty retargeting logic.

2026-12-12: rewritten for the work-rate controller (Jaroslav Review 02
§03B, consensus rollout step 3). The work-rate controller is PURE chain
data — no wall clock — so every test uses fixed epoch timestamps and is
fully deterministic.
"""

import time

import pytest
from quartz.blockchain import (
    Block, BlockHeader,
    retarget_difficulty_bits, adjust_difficulty,
)

# Fixed timestamp base. The work-rate controller never reads wall-clock
# time, so any base works; the 'count' dispatch tests pick an ancient
# base on purpose (nothing lands inside a wall-clock 600s window).
TS0 = 1_000_000_000


def _make_block(height: int, timestamp: int, difficulty: int = 12) -> Block:
    """Create a minimal block for testing."""
    header = BlockHeader(
        version=1,
        prev_block_hash=b'\x00' * 32,
        timestamp=timestamp,
        difficulty_target=difficulty,
        nonce=height,
    )
    return Block(header=header)


def _chain(bits, spacing, n, transition=None):
    """Uniform chain: n blocks at `spacing` seconds, all at `bits`.

    transition=(index, bits): blocks from `index` onward carry that bits
    value instead — a difficulty transition (n - index) blocks before
    the tip.
    """
    blocks = []
    for i in range(n):
        b = transition[1] if (transition and i >= transition[0]) else bits
        blocks.append(_make_block(i, TS0 + i * spacing, b))
    return blocks


class TestWorkRateRetarget:
    """Default dispatch path — §03B work-rate controller (integer math)."""

    def test_fewer_than_21_blocks_hold(self):
        """Not enough history to measure a work rate — hold."""
        blocks = _chain(12, 30, 20)
        assert retarget_difficulty_bits(12, blocks, 30) == 12

    def test_on_target_hold(self):
        """20×2^13 work over a 600s span = exactly target rate → hold."""
        blocks = _chain(13, 30, 21)
        assert retarget_difficulty_bits(13, blocks, 30) == 13

    def test_fast_blocks_climb_one_bit(self):
        """15s blocks = 2× target rate → +1 (max step; overshoot is the enemy)."""
        blocks = _chain(13, 15, 21)
        assert retarget_difficulty_bits(13, blocks, 30) == 14

    def test_slow_blocks_descend_one_bit(self):
        """60s blocks = 0.5× target rate → −1."""
        blocks = _chain(13, 60, 21)
        assert retarget_difficulty_bits(13, blocks, 30) == 12

    def test_hysteresis_slightly_fast_hold(self):
        """28s blocks → desired ≈ bits+0.10, inside the ±0.75 band → hold."""
        blocks = _chain(13, 28, 21)
        assert retarget_difficulty_bits(13, blocks, 30) == 13

    def test_hysteresis_slightly_slow_hold(self):
        """33s blocks → desired ≈ bits−0.14, inside the band → hold."""
        blocks = _chain(13, 33, 21)
        assert retarget_difficulty_bits(13, blocks, 30) == 13

    def test_band_edge_parity(self):
        """Integer 4th-power bands match the shadow's float log2 edges:
        22s → 13.44 hold, 20s → 13.59 hold, 17s → 13.82 climb."""
        assert retarget_difficulty_bits(13, _chain(13, 22, 21), 30) == 13
        assert retarget_difficulty_bits(13, _chain(13, 20, 21), 30) == 13
        assert retarget_difficulty_bits(13, _chain(13, 17, 21), 30) == 14

    def test_min_interval_blocks_change(self):
        """A transition 68s ago blocks the next change — the 600s minimum
        interval is the primary damping (band clearly wants a climb)."""
        blocks = _chain(13, 17, 30, transition=(25, 10))
        assert retarget_difficulty_bits(10, blocks, 30) == 10

    def test_min_interval_passes_deep_transition(self):
        """Transition 612s ago (36×17s) — interval passed, fast window
        climbs. Also proves the transition scan reaches deeper than the
        21-block measurement window."""
        blocks = _chain(13, 17, 40, transition=(3, 10))
        assert retarget_difficulty_bits(10, blocks, 30) == 11

    def test_clamp_at_maximum(self):
        blocks = _chain(32, 1, 21)
        assert retarget_difficulty_bits(32, blocks, 30) == 32

    def test_clamp_at_minimum(self):
        blocks = _chain(1, 600, 21)
        assert retarget_difficulty_bits(1, blocks, 30) == 1

    def test_zero_span_hold(self):
        """All timestamps equal → no measurable rate → hold (never spins)."""
        blocks = [_make_block(i, TS0, 12) for i in range(21)]
        assert retarget_difficulty_bits(12, blocks, 30) == 12

    def test_wall_clock_free(self, monkeypatch):
        """Pure chain data: a wildly different wall clock cannot change the
        decision (the demoted count-rule failed exactly this property)."""
        blocks = _chain(13, 60, 21)
        plain = retarget_difficulty_bits(13, blocks, 30)
        monkeypatch.setattr(time, 'time', lambda: 987_654_321.0)
        assert retarget_difficulty_bits(13, blocks, 30) == plain == 12


class TestControllerDispatch:
    """QUARTZ_DIFF_CONTROLLER selects the controller; default = workrate."""

    def test_default_is_workrate(self, monkeypatch):
        monkeypatch.delenv('QUARTZ_DIFF_CONTROLLER', raising=False)
        assert retarget_difficulty_bits(13, _chain(13, 30, 21), 30) == 13

    def test_workrate_explicit(self, monkeypatch):
        monkeypatch.setenv('QUARTZ_DIFF_CONTROLLER', 'workrate')
        assert retarget_difficulty_bits(13, _chain(13, 15, 21), 30) == 14

    def test_unknown_value_falls_back_to_workrate(self, monkeypatch):
        monkeypatch.setenv('QUARTZ_DIFF_CONTROLLER', 'bogus')
        assert retarget_difficulty_bits(13, _chain(13, 15, 21), 30) == 14

    def test_count_legacy_rollback(self, monkeypatch):
        monkeypatch.setenv('QUARTZ_DIFF_CONTROLLER', 'count')
        # Ancient timestamps: the count-rule's wall-clock window reads a
        # collapsed rate → −2. The same chain under the work-rate
        # controller holds (test_on_target_hold) — the controllers
        # disagree by design; this is the rollback lane.
        blocks = _chain(12, 30, 21)
        assert retarget_difficulty_bits(12, blocks, 30) == 10

    def test_count_single_block_early_return(self, monkeypatch):
        monkeypatch.setenv('QUARTZ_DIFF_CONTROLLER', 'count')
        blocks = _chain(12, 30, 1)
        assert retarget_difficulty_bits(12, blocks, 30) == 12


class TestAdjustDifficulty:
    """Test the original adjust_difficulty function (target-based)."""

    def test_basic_increase(self):
        """Slow blocks → target increases (easier)."""
        target = 1000
        new = adjust_difficulty(target, actual_time=200, expected_time=100)
        assert new > target  # target went up = easier

    def test_basic_decrease(self):
        """Fast blocks → target decreases (harder)."""
        target = 1000
        new = adjust_difficulty(target, actual_time=50, expected_time=100)
        assert new < target  # target went down = harder

    def test_clamp_25pct(self):
        """Should clamp to ±25% change."""
        target = 1000
        # Way too slow: 10x expected
        new = adjust_difficulty(target, actual_time=1000, expected_time=100)
        assert new <= int(target * 1.25)

        # Way too fast: 0.1x expected
        new = adjust_difficulty(target, actual_time=10, expected_time=100)
        assert new >= int(target * 0.75)

    def test_zero_time(self):
        """Zero actual time should not crash."""
        new = adjust_difficulty(1000, actual_time=0, expected_time=100)
        assert new >= 1
