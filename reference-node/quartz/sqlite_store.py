"""
SQLite chain store — 2026-12-13 storage port ("the switch").

Replaces the full-file chain.json rewrite as the block/state persistence
layer behind the QUARTZ_STORAGE=sqlite flag:

  QUARTZ_STORAGE=json    legacy lane (chain.json full rewrite) — unchanged
  QUARTZ_STORAGE=sqlite  chain.db (this module) — source of truth for
                         blocks + state metadata

Design (agreed with Norman, 2026-12-13):
  - chain.db holds every block (header blob, as-mined raw header stash,
    txs as the exact chain.json disk-dict JSON) plus the small state
    tables (balances / utxos / mempool / meta).
  - Blocks are WRITE-THROUGH: every accepted block lands in its row
    inside the append call, so a hard kill can lose at most the last
    state dump (same durability as chain.json's async writer) but never
    a committed block.
  - State (balances / UTXO set / mempool / difficulty / miners /
    pending msgs / node registry) stays IN MEMORY for hot paths and is
    dumped in one transaction on the same save() cadence chain.json used.
  - LazyBlockList is a Sequence-compatible replacement for the shared
    blocks list: consensus appends/pops/slice-assigns through it, the
    API layer indexes/slices/iterates through it. A bounded in-memory
    window (recent blocks) + LRU serves hot paths; anything older is
    fetched from SQLite on demand — that is where the RSS win comes from
    (a Pi Zero 2 W no longer holds all ~7k Block objects resident).
  - Wire formats are byte-identical: /api/v1/snapshot exports the same
    JSON shape (same key order as the chain.json writer), and
    /api/v1/blocks/since regenerates disk dicts through the same
    round-trip. The Pi/standby bootstrap cannot tell the difference.

Python 3 stdlib only (sqlite3 is stdlib).
"""

import collections
import hashlib
import json
import os
import sqlite3
import threading

from quartz.blockchain import Block, BlockHeader, Transaction

SCHEMA_VERSION = 1

# LazyBlockList tuning (blocks held in RAM).
DEFAULT_WINDOW = 2000        # recent-window cache (tip side: hot paths)
DEFAULT_LRU_CAP = 1024       # arbitrary-access LRU (explorer, fork scans)
DEFAULT_MISS_PREFETCH = 64   # rows fetched around a cache miss
DEFAULT_ITER_CHUNK = 512     # rows per query during full-chain iteration

_SCHEMA = """
CREATE TABLE IF NOT EXISTS blocks (
    height           INTEGER PRIMARY KEY,
    hash             TEXT NOT NULL,          -- header hash hex (informational)
    header           BLOB NOT NULL,          -- 80-byte canonical header
    raw_header       BLOB,                   -- P1 as-mined 80-byte buffer (NULL if none)
    raw_nonce        INTEGER,                -- P1 submitted nonce (NULL if none)
    txs              BLOB NOT NULL,          -- JSON array of chain.json tx dicts
    miner_id         TEXT NOT NULL,          -- body miner id hex (NOT in the 80-byte header)
    coinbase_address TEXT,                   -- coinbase payout address (informational)
    timestamp        INTEGER NOT NULL,
    difficulty_target INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS balances (
    address TEXT PRIMARY KEY,
    amount  INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS utxos (
    txid           TEXT NOT NULL,
    idx            INTEGER NOT NULL,
    amount         INTEGER NOT NULL,
    script         BLOB NOT NULL,
    created_height INTEGER NOT NULL,
    lock_until     INTEGER,
    PRIMARY KEY (txid, idx)
);
CREATE TABLE IF NOT EXISTS mempool (
    txid TEXT PRIMARY KEY,
    tx   TEXT NOT NULL                      -- chain.json tx-dict JSON
);
CREATE TABLE IF NOT EXISTS miner_registry (
    mkey          TEXT PRIMARY KEY,         -- address[:6] hex (matches in-memory keying)
    address       TEXT NOT NULL,
    hashrate      INTEGER NOT NULL,
    blocks_found  INTEGER NOT NULL,
    last_submit   REAL NOT NULL,
    first_seen    REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT                            -- JSON-encoded unless noted
);
"""


# ============================================================
# Tx disk-dict mapping (EXACT chain.json shapes — testnet.py's
# _block_to_disk_dict/_block_from_disk_dict semantics; kept in
# sync by the round-trip tests)
# ============================================================

def tx_to_disk_dict(tx: Transaction) -> dict:
    return {
        "version": tx.version,
        "inputs": [
            {"prev_hash": ph.hex(), "idx": idx, "sig": sig.hex(), "pubkey": pub.hex()}
            for ph, idx, sig, pub in tx.inputs
        ],
        "outputs": [
            {"amount": amt, "script": script.hex()}
            for amt, script in tx.outputs
        ],
        "locktime": tx.locktime,
        "data": tx.data.hex(),
    }


def tx_from_disk_dict(td: dict) -> Transaction:
    inputs = [
        (
            bytes.fromhex(ti['prev_hash']),
            ti['idx'],
            bytes.fromhex(ti['sig']),
            bytes.fromhex(ti['pubkey']),
        )
        for ti in td.get('inputs', [])
    ]
    outputs = [
        (to['amount'], bytes.fromhex(to['script']))
        for to in td.get('outputs', [])
    ]
    return Transaction(
        version=td.get('version', 1),
        inputs=inputs,
        outputs=outputs,
        locktime=td.get('locktime', 0),
        data=bytes.fromhex(td.get('data', '')),
    )


def block_txs_to_json(block: Block) -> bytes:
    return json.dumps([tx_to_disk_dict(tx) for tx in block.transactions],
                      separators=(',', ':')).encode('utf-8')


def _coinbase_payout(block: Block):
    """Informational coinbase payout address (first coinbase output whose
    script decodes as a wallet address); None for legacy/synthetic forms."""
    try:
        if not block.transactions:
            return None
        for _amt, script in block.transactions[0].outputs:
            try:
                s = script.decode('utf-8')
            except UnicodeDecodeError:
                continue
            if len(s) >= 26 and s[0] in 'QRT':
                return s
        return None
    except Exception:
        return None


def block_from_row(row) -> Block:
    """Reconstruct a Block from a blocks-table row (header blob + txs JSON).

    Restores the P1 as-mined raw-header stash when present — that is the
    bytes the board actually hashed (some firmware builds keep the nonce
    FIELD zero and append the nonce separately), and losing it re-opens
    the deserialized-block PoW bug that froze adoption on 2026-12-11.
    """
    (_h, header_blob, raw_header, raw_nonce, txs_blob,
     miner_id_hex) = row
    header = BlockHeader.deserialize(header_blob)
    header.miner_id = bytes.fromhex(miner_id_hex)
    transactions = [tx_from_disk_dict(td) for td in json.loads(txs_blob)]
    block = Block(header=header, transactions=transactions)
    if raw_header is not None:
        block._p1_raw_header = raw_header
    if raw_nonce is not None:
        block._p1_nonce = int(raw_nonce)
    return block


def disk_dict_from_block(block: Block) -> dict:
    """The chain.json / snapshot block dict (same key order as the
    chain.json writer: header, tx_count, txs)."""
    return {
        "header": {
            "version": block.header.version,
            "prev_block_hash": block.header.prev_block_hash.hex(),
            "merkle_root": block.header.merkle_root.hex(),
            "timestamp": block.header.timestamp,
            "difficulty_target": block.header.difficulty_target,
            "nonce": block.header.nonce,
            "miner_id": block.header.miner_id.hex(),
        },
        "tx_count": len(block.transactions),
        "txs": [tx_to_disk_dict(tx) for tx in block.transactions],
    }


# ============================================================
# Store
# ============================================================

class SQLiteChainStore:
    """SQLite persistence for blocks + small state tables.

    One connection, one RLock (all ops serialized — every op is
    sub-millisecond, contention is a non-issue at ~1 block / 30 s).
    WAL journal mode; synchronous=NORMAL (WAL-safe, no fsync per commit).
    """

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False,
                                     isolation_level=None)
        cur = self._conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA synchronous=NORMAL")
        cur.executescript(_SCHEMA)
        cur.close()
        self._conn.commit()
        with self._lock:
            row = self._conn.execute(
                "SELECT MAX(height) FROM blocks").fetchone()
            self._count = (row[0] + 1) if row and row[0] is not None else 0

    # ---- count / tip ----

    @property
    def block_count(self) -> int:
        """O(1): maintained in memory, seeded from MAX(height) at open."""
        return self._count

    def tip_height(self) -> int:
        return self._count - 1

    # ---- block rows ----

    def append_block(self, height: int, block: Block):
        """Write-through: one INSERT = one WAL commit (crash-safe per block)."""
        hdr = block.header.serialize()
        raw_hdr = getattr(block, '_p1_raw_header', None)
        raw_nonce = getattr(block, '_p1_nonce', None)
        if raw_hdr is not None and not isinstance(raw_hdr, (bytes, bytearray)):
            raw_hdr = None
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO blocks "
                "(height, hash, header, raw_header, raw_nonce, txs, "
                " miner_id, coinbase_address, timestamp, difficulty_target) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (height, block.header.hash.hex(), hdr,
                 bytes(raw_hdr) if raw_hdr is not None else None,
                 int(raw_nonce) if raw_nonce is not None else None,
                 block_txs_to_json(block),
                 block.header.miner_id.hex(),
                 _coinbase_payout(block),
                 block.header.timestamp,
                 block.header.difficulty_target))
            if height + 1 > self._count:
                self._count = height + 1

    def get_block(self, height: int):
        with self._lock:
            row = self._conn.execute(
                "SELECT hash, header, raw_header, raw_nonce, txs, miner_id "
                "FROM blocks WHERE height = ?", (height,)).fetchone()
        if row is None:
            return None
        return block_from_row(row)

    def get_range(self, start: int, stop: int):
        """Blocks for heights [start, stop) in height order."""
        if stop <= start:
            return []
        with self._lock:
            rows = self._conn.execute(
                "SELECT hash, header, raw_header, raw_nonce, txs, miner_id "
                "FROM blocks WHERE height >= ? AND height < ? ORDER BY height",
                (start, stop)).fetchall()
        return [block_from_row(r) for r in rows]

    def verify_chain_integrity(self) -> list:
        """Verify hash-linked contiguity of the stored block rows
        (Review 03 §04 P0-2, 2026-12-15: on restart, verify contiguous
        parent links before serving work).

        Recomputes SHA-256 over each stored 80-byte header blob — the
        hash column is informational, this recomputation is
        authoritative — and checks every block's prev_block_hash against
        the previous row's recomputed hash, plus row-height contiguity
        (no gaps). Returns a list of breach dicts; empty means clean.
        """
        breaches = []
        with self._lock:
            rows = self._conn.execute(
                "SELECT height, header FROM blocks ORDER BY height"
            ).fetchall()
        prev_hash = None
        prev_height = None
        for h, header_blob in rows:
            hdr_hash = hashlib.sha256(bytes(header_blob)).digest()
            if prev_height is not None and h != prev_height + 1:
                breaches.append(dict(height=h, kind='row-gap',
                                     expected=prev_height + 1, found=h))
            header = BlockHeader.deserialize(bytes(header_blob))
            if prev_hash is not None and header.prev_block_hash != prev_hash:
                breaches.append(dict(height=h, kind='parent-link',
                                     expected=prev_hash.hex(),
                                     found=header.prev_block_hash.hex()))
            prev_hash = hdr_hash
            prev_height = h
        return breaches

    def iter_blocks(self, chunk: int = DEFAULT_ITER_CHUNK):
        """Stream every block by height-chunked range queries (no
        unbounded materialization — full-chain scans stay RSS-flat)."""
        h = 0
        n = self._count
        while h < n:
            end = min(n, h + chunk)
            for blk in self.get_range(h, end):
                yield blk
            h = end

    def delete_tip(self) -> int:
        """Remove the tip row (reorg undo). Returns the removed height."""
        with self._lock:
            h = self._count - 1
            self._conn.execute("DELETE FROM blocks WHERE height = ?", (h,))
            self._count = h
            return h

    def replace_all_blocks(self, blocks) -> int:
        """Full table rewrite (reorg rollback: self.blocks[:] = old_blocks)."""
        with self._lock:
            self._conn.execute("BEGIN")
            self._conn.execute("DELETE FROM blocks")
            self._count = 0
            for h, blk in enumerate(blocks):
                self.append_block(h, blk)
            self._conn.execute("COMMIT")
            return self._count

    # ---- state dump / load ----

    def dump_state(self, balances, known_miners, current_difficulty,
                   synthetic_utxos, pending_msgs, mempool, utxo_set=None,
                   miner_last_mined=None, node_registry=None,
                   miner_stats=None, chain_height=None):
        """One-transaction dump of the small state tables.

        balances is written in dict-iteration order (rowid order preserves
        it for the round-trip). known_miners / difficulty /
        synthetic_utxos / pending_msgs / miner_last_mined /
        node_registry ride the meta table. mempool rows carry the same
        tx-dict JSON as chain.json's "mempool" array.

        chain_height (2026-12-15, Review 03 §04 P0-2): the tip height the
        balances snapshot corresponds to — the balances_height anchor the
        next boot's reconcile replays from.
        """
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                self._dump_state_inner(
                    balances, known_miners, current_difficulty,
                    synthetic_utxos, pending_msgs, mempool, utxo_set,
                    miner_last_mined, node_registry, miner_stats,
                    chain_height)
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def _dump_state_inner(self, balances, known_miners, current_difficulty,
                          synthetic_utxos, pending_msgs, mempool,
                          utxo_set=None, miner_last_mined=None,
                          node_registry=None, miner_stats=None,
                          chain_height=None):
        """State-table writes without transaction management — caller
        holds self._lock and an open transaction (dump_state wraps it;
        import_snapshot reuses it inside its own bulk transaction)."""
        mem_rows = []
        for tx in (mempool or []):
            mem_rows.append((tx.txid.hex(),
                             json.dumps(tx_to_disk_dict(tx),
                                        separators=(',', ':'))))
        utxo_rows = []
        if utxo_set is not None:
            try:
                for (txid, idx), u in utxo_set._utxos.items():
                    utxo_rows.append((txid.hex(), idx, u.amount,
                                      u.script_pubkey, u.created_height,
                                      u.lock_until))
            except AttributeError:
                utxo_rows = []
        self._conn.execute("DELETE FROM balances")
        self._conn.executemany(
            "INSERT INTO balances (address, amount) VALUES (?,?)",
            list(balances.items()))
        self._conn.execute("DELETE FROM utxos")
        self._conn.executemany(
            "INSERT OR REPLACE INTO utxos (txid, idx, amount, script,"
            " created_height, lock_until) VALUES (?,?,?,?,?,?)",
            utxo_rows)
        self._conn.execute("DELETE FROM mempool")
        self._conn.executemany(
            "INSERT OR REPLACE INTO mempool (txid, tx) VALUES (?,?)",
            mem_rows)
        # 2026-12-13: the miner registry — transport-derived poller stats
        # persisted across restarts (the graph's gray/stale state for
        # boards that go quiet). Keyed address[:6]-hex like the memory dict.
        reg_rows = []
        for _mk, _mv in (miner_stats or {}).items():
            reg_rows.append((_mk, _mv.get('address', ''),
                             _mv.get('hashrate', 0), _mv.get('blocks_found', 0),
                             _mv.get('last_submit', 0), _mv.get('first_seen', 0)))
        self._conn.execute("DELETE FROM miner_registry")
        self._conn.executemany(
            "INSERT INTO miner_registry (mkey, address, hashrate, blocks_found,"
            " last_submit, first_seen) VALUES (?,?,?,?,?,?)", reg_rows)
        meta = {
            "schema_version": json.dumps(SCHEMA_VERSION),
            "current_difficulty": json.dumps(int(current_difficulty)),
            "known_miners": json.dumps(list(known_miners or [])),
            "synthetic_utxos": json.dumps(list(synthetic_utxos or [])),
            "pending_msgs": json.dumps(list(pending_msgs or [])),
            "miner_last_mined": json.dumps(miner_last_mined or {}),
        }
        if chain_height is not None:
            meta["balances_height"] = json.dumps(int(chain_height))
        if node_registry is not None:
            meta["node_registry"] = json.dumps(node_registry)
        for k, v in meta.items():
            self._conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?,?)",
                (k, v))

    def load_state(self) -> dict:
        """Restore the small state (blocks are NOT materialized here —
        LazyBlockList serves them on demand)."""
        with self._lock:
            balances = {addr: amt for addr, amt in self._conn.execute(
                "SELECT address, amount FROM balances ORDER BY rowid")}
            meta = {k: v for k, v in self._conn.execute(
                "SELECT key, value FROM meta")}
            mempool_txs = [json.loads(t) for (t,) in self._conn.execute(
                "SELECT tx FROM mempool ORDER BY rowid")]
            utxo_rows = [
                {"txid": txid, "index": idx, "amount": amt,
                 "script": bytes(script), "created_height": ch,
                 "lock_until": lu}
                for txid, idx, amt, script, ch, lu in self._conn.execute(
                    "SELECT txid, idx, amount, script, created_height,"
                    " lock_until FROM utxos")]
        return {
            "balances": balances,
            "known_miners": json.loads(meta.get('known_miners', '[]')),
            "current_difficulty": json.loads(meta.get('current_difficulty', '13')),
            "synthetic_utxos": json.loads(meta.get('synthetic_utxos', '[]')),
            "pending_msgs": json.loads(meta.get('pending_msgs', '[]')),
            "miner_last_mined": json.loads(meta.get('miner_last_mined', '{}')),
            "balances_height": json.loads(meta.get('balances_height', 'null')),
            "miner_stats": {row[0]: {"address": row[1], "hashrate": row[2],
                                     "blocks_found": row[3], "last_submit": row[4],
                                     "first_seen": row[5]}
                            for row in self._conn.execute(
                                "SELECT mkey, address, hashrate, blocks_found,"
                                " last_submit, first_seen FROM miner_registry")},
            "node_registry": (json.loads(meta['node_registry'])
                              if 'node_registry' in meta else None),
            "mempool_txs": mempool_txs,
            "utxo_rows": utxo_rows,
            "schema_version": json.loads(meta.get('schema_version', '0')),
        }

    # ---- snapshot export / import ----

    def export_snapshot(self) -> dict:
        """The full chain.json shape, served byte-compatibly by
        /api/v1/snapshot in sqlite mode. Key order mirrors the chain.json
        writer exactly."""
        blocks = []
        for blk in self.iter_blocks():
            blocks.append(disk_dict_from_block(blk))
        st = self.load_state()
        return {
            "blocks": blocks,
            "balances": st["balances"],
            "known_miners": st["known_miners"],
            "current_difficulty": st["current_difficulty"],
            "synthetic_utxos": st["synthetic_utxos"],
            "pending_msgs": st["pending_msgs"],
            "mempool": st["mempool_txs"],
        }

    def import_snapshot(self, data: dict):
        """Bulk-replace the DB from a chain.json-shaped dict (migration +
        standby snapshot bootstrap). Blocks land as exact disk-dict rows
        (raw_header stash not present in chain.json — NULL)."""
        blocks = data.get('blocks') or []
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                self._conn.execute("DELETE FROM blocks")
                self._count = 0
                for h, bd in enumerate(blocks):
                    header = BlockHeader(
                        version=bd['header']['version'],
                        prev_block_hash=bytes.fromhex(bd['header']['prev_block_hash']),
                        merkle_root=bytes.fromhex(bd['header']['merkle_root']),
                        timestamp=bd['header']['timestamp'],
                        difficulty_target=bd['header']['difficulty_target'],
                        nonce=bd['header']['nonce'],
                        miner_id=bytes.fromhex(bd['header']['miner_id']),
                    )
                    txs = [tx_from_disk_dict(td) for td in bd.get('txs', [])]
                    blk = Block(header=header, transactions=txs)
                    txs_json = json.dumps(bd.get('txs', []),
                                          separators=(',', ':')).encode('utf-8')
                    # Reuse the canonical header blob — guarantee the stored
                    # bytes deserialize to exactly the source header.
                    hdr_blob = header.serialize()
                    self._conn.execute(
                        "INSERT INTO blocks (height, hash, header, raw_header,"
                        " raw_nonce, txs, miner_id, coinbase_address,"
                        " timestamp, difficulty_target) VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (h, header.hash.hex(), hdr_blob, None, None,
                         txs_json, header.miner_id.hex(),
                         _coinbase_payout(blk), header.timestamp,
                         header.difficulty_target))
                self._count = len(blocks)
                self._dump_state_inner(
                    balances=data.get('balances', {}),
                    known_miners=data.get('known_miners', []),
                    current_difficulty=data.get('current_difficulty', 13),
                    synthetic_utxos=data.get('synthetic_utxos', []),
                    pending_msgs=data.get('pending_msgs', []),
                    mempool=[tx_from_disk_dict(td)
                             for td in data.get('mempool', [])],
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return len(blocks)

    def checkpoint(self):
        """Checkpoint the WAL into the main db (before file-level archive
        or handoff of chain.db)."""
        with self._lock:
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def close(self):
        with self._lock:
            try:
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except Exception:
                pass
            self._conn.close()


# ============================================================
# LazyBlockList — Sequence-compatible shared blocks list
# ============================================================

class LazyBlockList(collections.abc.MutableSequence):
    """The shared blocks list (chain.blocks IS consensus.blocks) backed by
    SQLiteChainStore.

    Supported call-site patterns (audited 2026-12-13, testnet.py +
    consensus.py):
      len(blocks)                     -> height+1 (O(1) int)
      blocks[-1], blocks[i], blocks[-N:]  -> window cache / LRU / SQLite
      for b in blocks, enumerate(...) -> chunked DB streaming (RSS-flat)
      reversed(blocks)                -> via Sequence protocol (retarget)
      blocks.append(block)            -> SQLite write-through (consensus accept)
      blocks.pop()                    -> tip delete (reorg undo)
      blocks[:] = old_blocks          -> full table rewrite (reorg rollback)
      list(blocks)                    -> full materialization (reorg snapshot;
                                         rare, documented RSS spike)

    Concurrency: structural ops (append/pop/replace) hold the store lock;
    reads are lock-free (worst case a benign re-fetch). Blocks are
    immutable once adopted — cache coherence is append-only.
    """

    def __init__(self, store: SQLiteChainStore,
                 window: int = DEFAULT_WINDOW,
                 lru_cap: int = DEFAULT_LRU_CAP,
                 miss_prefetch: int = DEFAULT_MISS_PREFETCH):
        self._store = store
        self._count = store.block_count
        self._window = window
        self._lru_cap = lru_cap
        self._miss_prefetch = miss_prefetch
        self._window_cache = {}                 # height -> Block (recent)
        self._lru = collections.OrderedDict()   # height -> Block (arbitrary)

    # -- length --

    def __len__(self) -> int:
        return self._count

    # -- cache helpers --

    def _cache_get(self, height: int):
        blk = self._window_cache.get(height)
        if blk is not None:
            return blk
        blk = self._lru.get(height)
        if blk is not None:
            self._lru.move_to_end(height)
        return blk

    def _cache_put(self, height: int, blk, window: bool = False):
        if window:
            self._window_cache[height] = blk
            low = self._count - self._window
            stale = [h for h in self._window_cache if h < low]
            for h in stale:
                self._window_cache.pop(h, None)
        else:
            self._lru[height] = blk
            self._lru.move_to_end(height)
            while len(self._lru) > self._lru_cap:
                self._lru.popitem(last=False)

    def _fetch(self, height: int):
        """DB fetch on a cache miss — pulls a small neighborhood into the
        LRU so reverse scans and fork walks stay query-cheap."""
        start = max(0, height - self._miss_prefetch // 2)
        stop = min(self._count, height + self._miss_prefetch // 2 + 1)
        want = None
        for h, blk in zip(range(start, stop),
                          self._store.get_range(start, stop)):
            if h == height:
                want = blk
            else:
                self._cache_put(h, blk)
        return want

    # -- Sequence protocol --

    def __getitem__(self, index):
        if isinstance(index, slice):
            start, stop, step = index.indices(self._count)
            return [self[i] for i in range(start, stop, step)]
        n = self._count
        if index < 0:
            index += n
        if not 0 <= index < n:
            raise IndexError("block index out of range")
        blk = self._cache_get(index)
        if blk is not None:
            return blk
        return self._fetch(index)

    def __iter__(self):
        """Chunked streaming; heights already in cache are served from
        RAM. Iterating a snapshot count (set at start) — matches the
        conservative list()-snapshot semantics the scan call-sites
        assume."""
        h = 0
        n = self._count
        while h < n:
            blk = self._cache_get(h)
            if blk is not None:
                yield blk
                h += 1
                continue
            end = min(n, h + DEFAULT_ITER_CHUNK)
            for b in self._store.get_range(h, end):
                self._cache_put(h, b)   # rides the bounded LRU
                yield b
                h += 1

    def __contains__(self, block) -> bool:
        # Sequence mixin would iterate with ==; blocks don't define __eq__
        # so identity is the semantics — but a hash-indexed fast path is
        # worthless here, keep the mixin behavior.
        return any(b is block for b in self)

    def __reversed__(self):
        for i in range(self._count - 1, -1, -1):
            yield self[i]

    # -- mutations (consensus paths) --

    def append(self, block):
        with self._store._lock:
            height = self._count
            self._store.append_block(height, block)
            self._count = height + 1
            self._cache_put(height, block, window=True)

    def pop(self, index=-1):
        if index != -1 and index != self._count - 1:
            raise NotImplementedError("LazyBlockList.pop supports tip only")
        if self._count == 0:
            raise IndexError("pop from empty chain")
        with self._store._lock:
            tip_index = self._count - 1
            blk = self._cache_get(tip_index)
            if blk is None:
                blk = self._store.get_block(tip_index)
            removed = self._store.delete_tip()
            self._count = removed
            self._window_cache.pop(tip_index, None)
            self._lru.pop(tip_index, None)
            return blk

    def insert(self, index, value):
        raise NotImplementedError("consensus never inserts mid-list")

    def __setitem__(self, index, value):
        if isinstance(index, slice):
            # reorg rollback: self.blocks[:] = old_blocks
            with self._store._lock:
                self._store.replace_all_blocks(list(value))
                self._count = self._store.block_count
                self._window_cache.clear()
                self._lru.clear()
                # Re-seat the recent window from the replacement list.
                for h in range(max(0, self._count - self._window),
                               self._count):
                    blk = self._store.get_block(h)
                    if blk is not None:
                        self._window_cache[h] = blk
                return
        with self._store._lock:
            self._store.append_block(index, value)  # INSERT OR REPLACE
            self._count = max(self._count, index + 1)
            self._cache_put(index, value, window=True)

    def __delitem__(self, index):
        if index == -1 or index == self._count - 1:
            self.pop()
            return
        raise NotImplementedError("only tip deletion is supported (reorg)")

    # -- extras --

    def materialize(self) -> list:
        """Full snapshot as a real list (reorg `list(self.blocks)`; rare)."""
        return list(self)

    def stats(self) -> dict:
        return {
            "count": self._count,
            "window_cached": len(self._window_cache),
            "lru_cached": len(self._lru),
            "window": self._window,
            "lru_cap": self._lru_cap,
        }
