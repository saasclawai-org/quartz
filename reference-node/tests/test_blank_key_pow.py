"""
Blank-key PoW (2026-12-31) — a board with no eFuse mining key hashes with
32 zero bytes (main.c keeps s_mine_key at {0}; crystal_hash_v2 HMACs every
gate with it unconditionally). That form was in neither PoW matrix, so the
Heltec V3 landed only luck passes (19 of its 25 blocks came through under
other miners' registered keys).

These tests pin the fix: the blank key is a verified variant in the consensus
gate (submit-stash form AND the stash-less form a syncing peer rebuilds) and
in the stage-1 verify lane — and nothing that verified before changed.
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import quartz.consensus as _qc  # noqa: E402
from quartz.blockchain import Block, BlockHeader, Transaction  # noqa: E402
from quartz.consensus import UTXOSet, validate_block  # noqa: E402
from quartz.crystal_hash import (  # noqa: E402
    BLANK_DEVICE_KEY, crystal_hash_firmware, check_difficulty, SCRATCHPAD_SIZE)

SIZES = (16384, 32768, SCRATCHPAD_SIZE)
POW_REFUSAL = "PoW does not meet difficulty target"
GENESIS_TS = 1_700_000_000  # fixed → the mined nonces below are reproducible

# Real Heltec V3 finds (testnet blocks 20562 / 20394 / 20146 — public chain
# data): as-mined header, submitted nonce, served target. In each, the
# blank-key hash at 16 KB meets the target and no keyless variant does.
HELTEC_FINDS = [
    ("010000005694ac1405f450c82505057700312154b11f8002ba95291a200c11a58"
     "1047047773ee6458b9067e6346e73e1165fc437a13f667982006cb80126ba92b9"
     "96bd14de59346b0800000000000000", 43, 8),
    ("01000000c2f3f75350fe81d4165cff4c9e439bd487525067aee92c7511a54ac1"
     "2a9fca502fdde8aa60449b1a1e78437bc04d5e3c089f5bb5abbf6b9e37756e6cc"
     "0844f01be26346b0800000000000000", 178, 8),
    ("01000000982704d0d9270abfb4167f4acbb4d61d78c6fd5525f08986c8cb0909"
     "c0d96aacafcaab6f492f4f1270626f7fef11a95d9a04224066600cf3c05d32d3a"
     "043985e51e1336b0800000000000000", 222, 8),
]


# --- hash helpers -----------------------------------------------------------

def _hash(raw, nonce, sz=16384, fb=True, key=None):
    return crystal_hash_firmware(raw, nonce, scratchpad_size=sz,
                                 software_hmac_fallback=fb, device_key=key)


def _keyless_hit(raw, nonce, bits):
    return any(check_difficulty(_hash(raw, nonce, sz, fb), bits)
               for sz in SIZES for fb in (True, False))


def _blank_hit(raw, nonce, bits):
    return check_difficulty(_hash(raw, nonce, 16384, True, BLANK_DEVICE_KEY), bits)


def _find_nonce(raw, bits, key):
    """First nonce (from 0) whose ONLY target-meeting form is `key` @16 KB
    — not any of the six keyless variants, and not the blank key when the
    key under test is a different one."""
    n = 0
    while True:
        if (check_difficulty(_hash(raw, n, 16384, True, key), bits)
                and not _keyless_hit(raw, n, bits)
                and (key == BLANK_DEVICE_KEY or not _blank_hit(raw, n, bits))):
            return n
        n += 1


# --- block builders (same shapes the submit handler / a syncing peer produce)

def _genesis():
    g = Block.create_genesis(timestamp=GENESIS_TS, difficulty_target=12)
    target = 1 << (256 - 12)
    while int.from_bytes(g.header.hash, 'big') >= target:
        g.header.nonce += 1
    return g


def _template(prev, height, bits):
    """A served template: coinbase + the 80-byte header with its nonce
    field at zero (the classic as-mined buffer — the Heltec submits this
    form too)."""
    coinbase = Transaction.coinbase(b'\x00' * 6, 4_200_000_000, height)
    header = BlockHeader(version=1, prev_block_hash=prev.header.hash,
                         timestamp=GENESIS_TS + 60 * height,
                         difficulty_target=bits)
    block = Block(header=header, transactions=[coinbase])
    block.build_header()
    raw = bytes(block.header.serialize())
    assert len(raw) == 80 and raw[76:80] == b'\x00' * 4
    return coinbase, raw


def _as_submitted(raw, nonce, coinbase):
    """What the submit handler hands to accept_block: the submitted header
    verbatim as the as-mined input + the submitted nonce."""
    hdr = BlockHeader.deserialize(raw)
    hdr.nonce = nonce & 0xFFFFFFFF
    block = Block(header=hdr, transactions=[coinbase])
    block._p1_raw_header = raw
    block._p1_nonce = int(nonce)
    return block


def _as_synced(raw, nonce, coinbase):
    """The same block as a syncing peer rebuilds it from storage headers —
    no stash at all (the home node / the Pi take this path)."""
    hdr = BlockHeader.deserialize(raw)
    hdr.nonce = nonce & 0xFFFFFFFF
    return Block(header=hdr, transactions=[coinbase])


def _check(block, height, prev, bits):
    return validate_block(block=block, height=height, prev_block=prev,
                          utxo_set=UTXOSet(), current_difficulty=bits,
                          expected_difficulty=bits)


# --- fixtures ---------------------------------------------------------------

@pytest.fixture
def adopt(monkeypatch):
    """Adopt-mode PoW with an EMPTY device-key registry — the blank key is
    then the only keyed variant in the matrix."""
    monkeypatch.setattr(_qc, 'P1_POW_MODE', 'adopt')
    monkeypatch.setattr(_qc, 'DEVICE_KEYS', {})


@pytest.fixture
def no_blank_key(monkeypatch):
    """Pre-fix behaviour: the matrix's extra key is not the blank one."""
    monkeypatch.setattr(_qc, 'BLANK_DEVICE_KEY', bytes(range(32)))


# --- the consensus gate -----------------------------------------------------

class TestConsensusGate:
    def test_blank_key_block_is_accepted(self, adopt):
        g = _genesis()
        coinbase, raw = _template(g, 1, 6)
        nonce = _find_nonce(raw, 6, BLANK_DEVICE_KEY)
        ok, reason, _ = _check(_as_submitted(raw, nonce, coinbase), 1, g, 6)
        assert ok, reason

    def test_same_block_is_refused_when_the_blank_key_is_not_in_the_matrix(
            self, adopt, no_blank_key):
        g = _genesis()
        coinbase, raw = _template(g, 1, 6)
        nonce = _find_nonce(raw, 6, bytes(32))  # what the board hashed with
        ok, reason, _ = _check(_as_submitted(raw, nonce, coinbase), 1, g, 6)
        assert not ok
        assert reason == POW_REFUSAL

    def test_syncing_peer_rebuilds_it_without_the_stash(self, adopt):
        g = _genesis()
        coinbase, raw = _template(g, 1, 6)
        nonce = _find_nonce(raw, 6, BLANK_DEVICE_KEY)
        ok, reason, _ = _check(_as_synced(raw, nonce, coinbase), 1, g, 6)
        assert ok, reason

    def test_registered_key_share_still_verifies_first(self, adopt, monkeypatch):
        key = bytes(range(32))
        monkeypatch.setattr(_qc, 'DEVICE_KEYS', {'Qx': key.hex()})
        g = _genesis()
        coinbase, raw = _template(g, 1, 6)
        nonce = _find_nonce(raw, 6, key)
        ok, reason, _ = _check(_as_synced(raw, nonce, coinbase), 1, g, 6)
        assert ok, reason

    def test_stashed_key_share_still_verifies(self, adopt):
        key = bytes(range(32))
        g = _genesis()
        coinbase, raw = _template(g, 1, 6)
        nonce = _find_nonce(raw, 6, key)
        block = _as_submitted(raw, nonce, coinbase)
        block._p1_device_key = key.hex()
        ok, reason, _ = _check(block, 1, g, 6)
        assert ok, reason


@pytest.mark.parametrize("raw_hex,nonce,bits", HELTEC_FINDS,
                         ids=["h20562", "h20394", "h20146"])
class TestRealHeltecFinds:
    def test_the_blank_key_is_what_meets_the_target(self, raw_hex, nonce, bits):
        raw = bytes.fromhex(raw_hex)
        assert _blank_hit(raw, nonce, bits)
        assert not _keyless_hit(raw, nonce, bits)

    def test_pow_gate_passes(self, adopt, raw_hex, nonce, bits):
        raw = bytes.fromhex(raw_hex)
        coinbase = Transaction.coinbase(b'\x00' * 6, 4_200_000_000, 1)
        ok, reason, _ = _check(_as_submitted(raw, nonce, coinbase), 1, _genesis(), bits)
        # the real header points at the real chain, so the block stops at
        # linkage — the PoW gate is what must no longer refuse it
        assert reason != POW_REFUSAL, reason

    def test_pow_gate_passes_without_the_stash_too(self, adopt, raw_hex, nonce, bits):
        raw = bytes.fromhex(raw_hex)
        coinbase = Transaction.coinbase(b'\x00' * 6, 4_200_000_000, 1)
        ok, reason, _ = _check(_as_synced(raw, nonce, coinbase), 1, _genesis(), bits)
        assert reason != POW_REFUSAL, reason

    def test_without_the_blank_key_the_gate_refused_it(
            self, adopt, no_blank_key, raw_hex, nonce, bits):
        raw = bytes.fromhex(raw_hex)
        coinbase = Transaction.coinbase(b'\x00' * 6, 4_200_000_000, 1)
        ok, reason, _ = _check(_as_submitted(raw, nonce, coinbase), 1, _genesis(), bits)
        assert reason == POW_REFUSAL


# --- the stage-1 verify lane (observational stats) --------------------------

class _Chain:
    def __init__(self, jobs):
        self._served_jobs = jobs
        self._verify_stats = {
            'shares': 0, 'structural_pass': 0, 'unknown_job': 0,
            'header_mismatch': 0, 'pow_pass': 0, 'pow_fail': 0,
            'verify_errors': 0, 'queue_dropped': 0, 'relay_submits': 0,
        }


class TestVerifyLane:
    def test_blank_key_share_counts_as_pow_pass(self):
        import testnet
        raw_hex, nonce, bits = HELTEC_FINDS[0]
        raw = bytes.fromhex(raw_hex)
        chain = _Chain({'job-1': {'header_bytes': raw, 'target_bits': bits}})
        testnet._p1_verify_one(chain, 'job-1', nonce, raw_hex, 'Qqn4yfk')
        st = chain._verify_stats
        assert st['shares'] == 1
        assert st['structural_pass'] == 1
        assert st['pow_pass'] == 1
        assert st['pow_fail'] == 0
        assert st['pow_pass_zerokey_16k'] == 1

    def test_share_below_target_still_counts_as_pow_fail(self):
        import testnet
        raw_hex, _nonce, bits = HELTEC_FINDS[0]
        raw = bytes.fromhex(raw_hex)
        chain = _Chain({'job-1': {'header_bytes': raw, 'target_bits': bits + 8}})
        testnet._p1_verify_one(chain, 'job-1', _nonce, raw_hex, 'Qqn4yfk')
        st = chain._verify_stats
        assert st['pow_pass'] == 0
        assert st['pow_fail'] == 1
