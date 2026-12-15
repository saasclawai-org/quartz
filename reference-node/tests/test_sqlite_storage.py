"""SQLite storage port tests (2026-12-13 "the switch").

Covers the QUARTZ_STORAGE=sqlite lane:
  - LazyBlockList Sequence semantics (negative index, slices, append, pop,
    slice-assign, iteration, reversed, len == height+1)
  - write-through durability (reopen the DB, blocks are there)
  - json → sqlite equivalence (tip / hash / balances / supply / blocks/since
    wire dicts identical between storage lanes)
  - raw-header stash round-trip (adopt → persist → reload → P1 adopt-mode
    PoW replay still passes — the 2026-12-11 deserialized-block freeze)
  - snapshot export shape identical to the chain.json writer's shape
  - boot-time auto-migration (chain.json present, chain.db absent)
"""

import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

import testnet
from quartz import consensus as _qc
from quartz.blockchain import Block, BlockHeader, Transaction
from quartz.crystal_hash import crystal_hash_firmware, check_difficulty
from quartz.sqlite_store import (
    SQLiteChainStore, LazyBlockList, disk_dict_from_block, tx_from_disk_dict,
)


# ============================================================
# fixtures
# ============================================================

@pytest.fixture
def json_chain(tmp_path, monkeypatch):
    """A QuartzChain in the legacy json lane writing to a temp dir."""
    monkeypatch.setenv('QUARTZ_STORAGE', 'json')
    monkeypatch.setattr(testnet, 'DATA_DIR', str(tmp_path))
    monkeypatch.setattr(testnet, 'CHAIN_FILE', str(tmp_path / 'chain.json'))
    monkeypatch.setattr(testnet, 'PENDING_MSGS_FILE', str(tmp_path / 'pending_msgs.json'))
    monkeypatch.setattr(testnet, 'DEV_WALLET_FILE', str(tmp_path / 'dev-wallet.json'))
    return testnet.QuartzChain()


@pytest.fixture
def sqlite_chain(tmp_path, monkeypatch):
    """A QuartzChain in the sqlite lane writing to a temp dir."""
    monkeypatch.setenv('QUARTZ_STORAGE', 'sqlite')
    monkeypatch.setattr(testnet, 'DATA_DIR', str(tmp_path))
    monkeypatch.setattr(testnet, 'CHAIN_FILE', str(tmp_path / 'chain.json'))
    monkeypatch.setattr(testnet, 'PENDING_MSGS_FILE', str(tmp_path / 'pending_msgs.json'))
    monkeypatch.setattr(testnet, 'DEV_WALLET_FILE', str(tmp_path / 'dev-wallet.json'))
    return testnet.QuartzChain()


def _mine_blocks(chain, n, addr='Qq82MvBbjUwhQ3BjD7Z9Rs8XGSc1JZmWgi'):
    mined = []
    for _ in range(n):
        blk = chain.mine_block(b'\xaa\xbb\xcc\x01\x00\x01', 'test-miner',
                               miner_addr=addr)
        mined.append(blk)
    return mined


def _chain_fingerprint(chain):
    """The invariants the switch must preserve across storage lanes."""
    return {
        'height': len(chain.blocks) - 1,
        'best_hash': chain.blocks[-1].header.hash.hex(),
        'genesis_hash': chain.blocks[0].header.hash.hex(),
        'balances': dict(chain.balances),
        'supply': sum(chain.balances.values()),
        'difficulty': chain.current_difficulty,
        'known_miners': {m.hex() for m in chain.known_miners},
    }


# ============================================================
# LazyBlockList semantics
# ============================================================

class TestLazyBlockListSemantics:
    def _build(self, n=5):
        import tempfile
        d = tempfile.mkdtemp()
        store = SQLiteChainStore(os.path.join(d, 'chain.db'))
        lst = LazyBlockList(store)
        hashes = []
        for h in range(n):
            hdr = BlockHeader(version=1,
                              prev_block_hash=hashes[-1] if hashes else b'\x00' * 32,
                              timestamp=1700000000 + h, difficulty_target=12,
                              miner_id=b'\x01' * 6)
            blk = Block(header=hdr,
                        transactions=[Transaction.coinbase(
                            b'\x01' * 6, 42 * 10**8, h,
                            payout_addr='Qq82MvBbjUwhQ3BjD7Z9Rs8XGSc1JZmWgi')])
            blk.build_header()
            lst.append(blk)
            hashes.append(blk.header.hash)
        return store, lst, hashes

    def test_len_is_height_plus_one(self):
        _s, lst, _h = self._build(5)
        assert len(lst) == 5  # height 4 + 1

    def test_negative_index(self):
        _s, lst, hashes = self._build(5)
        assert lst[-1].header.hash == hashes[-1]
        assert lst[-2].header.hash == hashes[-2]
        assert lst[-5].header.hash == hashes[0]
        with pytest.raises(IndexError):
            lst[-6]

    def test_forward_index_and_bounds(self):
        _s, lst, hashes = self._build(5)
        assert lst[0].header.hash == hashes[0]
        assert lst[4].header.hash == hashes[4]
        with pytest.raises(IndexError):
            lst[5]

    def test_slices(self):
        _s, lst, hashes = self._build(8)
        assert [b.header.hash for b in lst[-3:]] == hashes[-3:]
        assert [b.header.hash for b in lst[1:4]] == hashes[1:4]
        assert [b.header.hash for b in lst[::2]] == hashes[::2]
        assert lst[:] == list(lst)

    def test_iteration_and_reversed(self):
        _s, lst, hashes = self._build(8)
        assert [b.header.hash for b in lst] == hashes
        assert [b.header.hash for b in reversed(lst)] == list(reversed(hashes))

    def test_pop_removes_tip_from_store(self):
        store, lst, hashes = self._build(5)
        popped = lst.pop()
        assert popped.header.hash == hashes[-1]
        assert len(lst) == 4
        assert store.block_count == 4
        with pytest.raises(IndexError):
            lst[4]
        # durability: a fresh store on the same file agrees
        store2 = SQLiteChainStore(store.db_path)
        assert store2.block_count == 4

    def test_slice_assignment_replaces_all(self):
        store, lst, hashes = self._build(5)
        old = lst.materialize()
        lst[:] = old[:3]
        assert len(lst) == 3
        assert store.block_count == 3
        assert lst[-1].header.hash == hashes[2]

    def test_stale_cache_after_replace(self):
        store, lst, _hashes = self._build(5)
        old = lst.materialize()
        lst[:] = old[:2]
        # every previously-cached index must now resolve to the new content
        assert len(lst) == 2
        assert [b.header.timestamp for b in lst] == \
            [b.header.timestamp for b in old[:2]]

    def test_cold_start_from_db(self):
        """len/index/iter work with an EMPTY cache (fresh boot path)."""
        store, lst, hashes = self._build(5)
        cold = LazyBlockList(store, window=0, lru_cap=0)
        assert len(cold) == 5
        assert cold[-1].header.hash == hashes[-1]
        assert cold[2].header.hash == hashes[2]
        assert [b.header.hash for b in cold] == hashes

    def test_identity_shared_between_chain_and_consensus(self, sqlite_chain):
        """chain.blocks IS consensus.blocks (same wrapper object)."""
        assert sqlite_chain.blocks is sqlite_chain.consensus.blocks


# ============================================================
# write-through durability + state round-trip
# ============================================================

class TestDurability:
    def test_blocks_written_through_on_append(self, sqlite_chain):
        _mine_blocks(sqlite_chain, 3)
        # reopen the DB independently — blocks must be on disk already
        store2 = SQLiteChainStore(sqlite_chain._db_path)
        assert store2.block_count == 4  # genesis + 3
        assert store2.get_block(3) is not None

    def test_state_round_trip(self, sqlite_chain):
        _mine_blocks(sqlite_chain, 2)
        sqlite_chain.flush_save()
        fp = _chain_fingerprint(sqlite_chain)

        # boot a second chain from the same DB (no json file involved)
        st = SQLiteChainStore(sqlite_chain._db_path).load_state()
        assert st['balances'] == fp['balances']
        assert set(st['known_miners']) == fp['known_miners']
        assert st['current_difficulty'] == fp['difficulty']

    def test_utxo_table_matches_consensus_rebuild(self, sqlite_chain):
        """The consensus engine rebuilds its UTXO set from blocks at boot;
        the dumped utxos table must agree with that rebuild."""
        from quartz.consensus import ConsensusEngine, UTXOSet
        _mine_blocks(sqlite_chain, 2)
        sqlite_chain.flush_save()
        st = SQLiteChainStore(sqlite_chain._db_path).load_state()
        live = {(u.txid.hex(), idx): {'amount': u.amount,
                                      'script': u.script_pubkey.hex(),
                                      'created_height': u.created_height}
                for (txid, idx), u in sqlite_chain.consensus.utxo_set._utxos.items()}
        dumped = {(r['txid'], r['index']): {'amount': r['amount'],
                                            'script': r['script'].hex(),
                                            'created_height': r['created_height']}
                  for r in st['utxo_rows']}
        assert live == dumped


# ============================================================
# json lane → sqlite lane equivalence
# ============================================================

class TestLaneEquivalence:
    def test_migrate_boot_compare(self, json_chain, tmp_path, monkeypatch):
        """Mine on the json lane, flush chain.json, boot a fresh json chain
        from it (same load path/clamp), migrate, boot the sqlite lane —
        every fingerprint invariant identical."""
        _mine_blocks(json_chain, 3)
        json_chain.flush_save()
        chain_json_path = os.path.join(str(tmp_path), 'chain.json')
        with open(chain_json_path) as f:
            data = json.load(f)

        # reference fingerprint: a FRESH json-mode boot from that file
        # (applies the documented boot-clamp exactly like the seed does)
        monkeypatch.setenv('QUARTZ_STORAGE', 'json')
        json_boot = testnet.QuartzChain()
        fp_json = _chain_fingerprint(json_boot)

        # migrate into a sqlite store in a second dir
        import tempfile
        d2 = tempfile.mkdtemp()
        store = SQLiteChainStore(os.path.join(d2, 'chain.db'))
        n = store.import_snapshot(data)
        assert n == len(data['blocks'])

        # boot the sqlite lane on that db
        monkeypatch.setattr(testnet, 'DATA_DIR', d2)
        monkeypatch.setattr(testnet, 'CHAIN_FILE', os.path.join(d2, 'chain.json'))
        monkeypatch.setattr(testnet, 'PENDING_MSGS_FILE',
                            os.path.join(d2, 'pending_msgs.json'))
        monkeypatch.setattr(testnet, 'DEV_WALLET_FILE',
                            os.path.join(d2, 'dev-wallet.json'))
        monkeypatch.setenv('QUARTZ_STORAGE', 'sqlite')
        sql_chain = testnet.QuartzChain()
        fp_sql = _chain_fingerprint(sql_chain)
        assert fp_sql == fp_json

        # blocks/since wire dicts identical (p2p sync shape — the sync
        # serializer omits tx_count; strip it from the export dicts)
        assert [testnet._block_to_disk_dict(b) for b in sql_chain.blocks[-2:]] == \
            [testnet._block_to_disk_dict(b) for b in json_boot.blocks[-2:]]

    def test_snapshot_export_matches_chain_json_shape(self, sqlite_chain):
        """Exported snapshot = exactly the chain.json writer's top-level
        shape (keys, order, per-block disk-dict shape)."""
        _mine_blocks(sqlite_chain, 2)
        sqlite_chain.flush_save()
        snap = sqlite_chain._store.export_snapshot()
        assert list(snap.keys()) == ["blocks", "balances", "known_miners",
                                     "current_difficulty", "synthetic_utxos",
                                     "pending_msgs", "mempool"]
        assert len(snap['blocks']) == 3
        for bd in snap['blocks']:
            assert list(bd.keys()) == ["header", "tx_count", "txs"]
            assert list(bd['header'].keys()) == ["version", "prev_block_hash",
                                                 "merkle_root", "timestamp",
                                                 "difficulty_target", "nonce",
                                                 "miner_id"]
        # and it serializes to valid JSON that _block_from_disk_dict consumes
        for bd in snap['blocks']:
            blk = testnet._block_from_disk_dict(bd)
            # _block_to_disk_dict (blocks/since wire shape) omits tx_count —
            # header+txs must match the export exactly
            assert testnet._block_to_disk_dict(blk) == \
                {"header": bd["header"], "txs": bd["txs"]}


# ============================================================
# raw-header stash round-trip (the 2026-12-11 PoW freeze)
# ============================================================

POW_BITS = 8  # cheap CrystalHash target for tests (~0.7s per proof)


def _make_pow_block(height, prev_hash, bits=POW_BITS):
    """Build a block whose CrystalHash proof lives in an as-mined raw
    buffer with the nonce FIELD at zero (classic-board form: the nonce is
    appended after the 80 bytes, never embedded).

    2026-12-15: timestamp is now-based — the chain-relative timestamp
    bound (Review 03 §05) rejects headers that lag their parent by more
    than TIMESTAMP_SKEW_S, and the fixed 2023 epoch used to trip it. The
    stash round-trip (this test's subject) is timestamp-agnostic."""
    hdr = BlockHeader(version=1, prev_block_hash=prev_hash,
                      timestamp=int(time.time()) + height,
                      difficulty_target=bits,
                      miner_id=b'\x51\x71\x38\x32\x4D\x76')
    blk = Block(header=hdr, transactions=[Transaction.coinbase(
        b'\x51\x71\x38\x32\x4D\x76', 42 * 10**8, height,
        payout_addr='R226s94zpHFzZwaRr3dnv9usBooC4YDsFd')])
    blk.build_header()
    base = blk.header.serialize()[:76] + b'\x00\x00\x00\x00'  # nonce field 0
    nonce = None
    for n in range(100000):
        vh = crystal_hash_firmware(base, n, scratchpad_size=16384,
                                   software_hmac_fallback=True)
        if check_difficulty(vh, bits):
            nonce = n
            break
    assert nonce is not None
    blk.header.nonce = nonce
    blk.header.difficulty_target = bits
    blk._p1_raw_header = base          # as-mined: nonce FIELD zero
    blk._p1_nonce = nonce              # submitted nonce (appended form)
    return blk


class TestRawHeaderRoundTrip:
    def test_adopt_pow_replay_after_storage_round_trip(self, sqlite_chain,
                                                       monkeypatch):
        """Adopt a P1 block (raw-header PoW), let it persist, reload from
        the DB, and replay the adopt-mode PoW validation on the reloaded
        block — the exact sequence that froze adoption on 2026-12-11 when
        the stash was lost."""
        monkeypatch.setattr(_qc, 'P1_POW_MODE', 'adopt')
        # the PoW test block claims POW_BITS — align the engine so the
        # mined-vs-claimed check passes (the fleet-facing difficulty dance
        # is out of scope here; the stash round-trip is the subject)
        sqlite_chain.consensus.current_difficulty = POW_BITS
        sqlite_chain.current_difficulty = POW_BITS
        blk = _make_pow_block(1, sqlite_chain.blocks[-1].header.hash)
        ok, reason = sqlite_chain.consensus.accept_block(blk)
        assert ok, reason
        assert len(sqlite_chain.blocks) == 2
        sqlite_chain.flush_save()

        # Reload the block fresh from the DB — stash must survive
        store2 = SQLiteChainStore(sqlite_chain._db_path)
        reloaded = store2.get_block(1)
        assert getattr(reloaded, '_p1_raw_header', None) == blk._p1_raw_header
        assert getattr(reloaded, '_p1_nonce', None) == blk._p1_nonce

        # Boot a whole new chain on the same DB — the stash must ride the
        # boot round-trip and the PoW must replay over the as-mined bytes
        # (the exact sequence that froze adoption on 2026-12-11 when a
        # storage round-trip lost the stash).
        monkeypatch.setenv('QUARTZ_STORAGE', 'sqlite')
        chain2 = testnet.QuartzChain()
        assert len(chain2.blocks) == 2
        reloaded_tip = chain2.blocks[-1]
        assert getattr(reloaded_tip, '_p1_raw_header', None) == blk._p1_raw_header
        assert getattr(reloaded_tip, '_p1_nonce', None) == blk._p1_nonce
        # The consensus PoW gauntlet's candidate matrix over the stash:
        # with _p1_raw_header present the validator tries the raw bytes
        # verbatim (+ submitted nonce) across firmware variants.
        _ser = reloaded_tip._p1_raw_header
        _nonce = reloaded_tip._p1_nonce
        pow_checked = False
        for _sz in (16384, 32768, 262144):
            for _fb in (True, False):
                vh = crystal_hash_firmware(_ser, _nonce,
                                           scratchpad_size=_sz,
                                           software_hmac_fallback=_fb)
                if check_difficulty(vh, reloaded_tip.header.difficulty_target):
                    pow_checked = True
                    break
            if pow_checked:
                break
        assert pow_checked, "PoW replay over the raw stash failed after round-trip"

    def test_blocks_without_stash_still_round_trip(self, sqlite_chain):
        """Synced/migrated blocks carry no raw stash (NULL columns) —
        deserialization must not fabricate one."""
        _mine_blocks(sqlite_chain, 1)
        sqlite_chain.flush_save()
        store2 = SQLiteChainStore(sqlite_chain._db_path)
        for h in range(store2.block_count):
            b = store2.get_block(h)
            assert not hasattr(b, '_p1_raw_header')
            assert not hasattr(b, '_p1_nonce')


# ============================================================
# boot-time auto-migration + json lane untouched
# ============================================================

class TestAutoMigration:
    def test_sqlite_boot_migrates_existing_chain_json(self, json_chain,
                                                      tmp_path, monkeypatch):
        """The deploy path: flip QUARTZ_STORAGE=sqlite on a node with an
        existing chain.json — boot migrates in place, chain.json survives
        untouched (rollback lane)."""
        _mine_blocks(json_chain, 2)
        json_chain.flush_save()
        chain_json_path = os.path.join(str(tmp_path), 'chain.json')
        before = open(chain_json_path, 'rb').read()
        # reference fingerprint from a fresh json boot (same load path)
        monkeypatch.setenv('QUARTZ_STORAGE', 'json')
        fp_json = _chain_fingerprint(testnet.QuartzChain())

        monkeypatch.setenv('QUARTZ_STORAGE', 'sqlite')
        sql_chain = testnet.QuartzChain()  # same dir, chain.json present
        assert os.path.exists(sql_chain._db_path)
        fp_sql = _chain_fingerprint(sql_chain)
        assert fp_sql == fp_json
        assert open(chain_json_path, 'rb').read() == before

    def test_json_mode_never_creates_db(self, json_chain):
        _mine_blocks(json_chain, 1)
        json_chain.flush_save()
        assert not os.path.exists(json_chain._db_path)

    def test_invalid_storage_mode_rejected(self, monkeypatch, tmp_path):
        monkeypatch.setenv('QUARTZ_STORAGE', 'postgres')
        monkeypatch.setattr(testnet, 'DATA_DIR', str(tmp_path))
        with pytest.raises(SystemExit):
            testnet.QuartzChain()


# ============================================================
# consensus paths through the lazy list
# ============================================================

class TestConsensusThroughLazyList:
    def test_mine_append_and_reorg_rollback(self, sqlite_chain):
        """accept_block appends through the wrapper; the reorg rollback
        (self.blocks[:] = old_blocks) rewrites the DB — both must leave
        store and list consistent."""
        _mine_blocks(sqlite_chain, 3)
        assert len(sqlite_chain.blocks) == 4
        assert sqlite_chain._store.block_count == 4
        tip = sqlite_chain.blocks[-1]
        assert sqlite_chain.blocks[-1] is \
            sqlite_chain.consensus.blocks[-1]

        # simulate the reorg-rollback write pattern directly:
        old = sqlite_chain.blocks.materialize()
        sqlite_chain.blocks[:] = old
        assert sqlite_chain._store.block_count == 4
        assert [b.header.hash for b in sqlite_chain.blocks] == \
            [b.header.hash for b in old]

    def test_full_chain_scan_sees_all_blocks(self, sqlite_chain):
        """Explorer scans (get_address, miner stats) iterate the whole
        chain through __iter__ — must see every block exactly once."""
        _mine_blocks(sqlite_chain, 5)
        seen = [b.header.hash for b in sqlite_chain.blocks]
        assert len(seen) == 6
        assert len(set(seen)) == 6
        # and the coinbase_wins scan (runs at every sqlite boot) agrees
        sqlite_chain._rebuild_coinbase_wins()
        assert sqlite_chain.coinbase_wins
        addr_key = 'Qq82MvBbjUwhQ3BjD7Z9Rs8XGSc1JZmWgi'.encode()[:6].hex()
        assert sqlite_chain.coinbase_wins[addr_key]['blocks_found'] == 5
