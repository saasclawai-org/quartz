# SQLite Storage Port — "The Switch" (2026-12-13)

**Outcome: DELIVERED — full switch, both lanes green, wire formats byte-identical, RSS win real and growing with chain height.**

Branch: `sqlite-storage-port` (quartz repo). Deployment is Norman's, behind `QUARTZ_STORAGE=sqlite`.

---

## 1. What was built

| Piece | File | What it does |
|---|---|---|
| Store + lazy list | `reference-node/quartz/sqlite_store.py` (new) | `SQLiteChainStore` (chain.db access, WAL) + `LazyBlockList` (Sequence-compatible shared blocks list) |
| Node wiring | `reference-node/testnet.py` | `QUARTZ_STORAGE` env (`json` default / `sqlite`), sqlite load/save branches, snapshot export, standby resync + genesis-follow for the DB, **boot-time auto-migration** |
| Fork-index fix | `reference-node/quartz/consensus.py` | ONE surgical refactor (see §4) — without it the fork index pinned every Block in RAM and the lazy list saved nothing |
| Migration tool | `reference-node/scripts/migrate-chain-json.py` | one command, full invariant verification, atomic swap, prints RSS |
| Measurement | `reference-node/scripts/measure-scratch-boot.py` | scratch boot harness (boot time, RSS, endpoint capture, SIGTERM) |
| Tests | `reference-node/tests/test_sqlite_storage.py` (new, 22 tests) + 1 assertion updated in `test_consensus.py` | lazy-list semantics, durability, lane equivalence, raw-header round-trip, auto-migration, consensus-through-lazy-list |

Python 3 stdlib only (`sqlite3`). No new deps. No wire-format changes. No consensus-rule changes.

## 2. How it works

- `QUARTZ_STORAGE=json` (default when unset): **bit-for-bit today's behavior** — chain.json full rewrite, plain list, untouched code paths.
- `QUARTZ_STORAGE=sqlite`:
  - `chain.db` (WAL journal, `synchronous=NORMAL`) becomes the source of truth for **blocks**; every accepted block is written through **inside `LazyBlockList.append`** (one WAL commit per block — a hard kill can lose at most the last *state* dump, never a committed block).
  - **Small state** (balances / UTXO set / mempool / difficulty / known_miners / synthetic_utxos / pending_msgs / miner_last_mined / node_registry) stays in memory for hot paths and is dumped in one transaction on the **same `save()` cadence chain.json had** (`save()` → dirty flag → single writer thread; SIGTERM flush unchanged).
  - `chain.blocks` and `consensus.blocks` are the **same `LazyBlockList` instance**; all 90+ call-site patterns work through it (see seam map).
  - Boot: if `chain.db` is missing but `chain.json` exists → **auto-migrate** (temp DB → atomic rename; crash-safe; `chain.json` is never modified or removed — it stays the one-env-var rollback lane).
  - UTXO set is still **rebuilt from blocks** at engine init (identical to json mode); the `utxos` table is a durability/audit artifact and is cross-checked in tests.
- Rollback = unset the env var (json lane still fully works, even against a node that has been running sqlite — chain.json just stops being updated while in sqlite mode, so flip back only when chain.json is still current, or re-migrate from a fresh snapshot).

## 3. Schema (chain.db)

```sql
blocks(height INTEGER PRIMARY KEY, hash TEXT, header BLOB /*80-byte canonical*/,
       raw_header BLOB NULL /*P1 as-mined buffer*/, raw_nonce INTEGER NULL,
       txs BLOB /*JSON: exact chain.json tx-dict array*/, miner_id TEXT,
       coinbase_address TEXT, timestamp INTEGER, difficulty_target INTEGER)
balances(address TEXT PRIMARY KEY, amount INTEGER)
utxos(txid TEXT, idx INTEGER, amount INTEGER, script BLOB,
      created_height INTEGER, lock_until INTEGER, PRIMARY KEY(txid, idx))
mempool(txid TEXT PRIMARY KEY, tx TEXT /*tx-dict JSON*/)
meta(key TEXT PRIMARY KEY, value TEXT)   -- current_difficulty, known_miners,
                                         -- synthetic_utxos, pending_msgs,
                                         -- miner_last_mined, node_registry,
                                         -- schema_version
```

- `raw_header`/`raw_nonce` restore the P1 as-mined stash on reload → **PoW replay over the board's exact bytes survives restarts** (the deserialized-block bug that froze adoption on Dec 11 is structurally closed for locally-adopted blocks; json mode loses the stash every restart — sqlite is strictly better here).
- `hash` column enables content-addressed height lookups (fork resolution, §4).
- Real-data size: chain.json 7.97 MB → chain.db **4.9 MB**.

## 4. The one consensus.py change — fork-tree index de-pinning (documented, allowed)

**Audit finding:** `consensus._block_index` stored `hash → Block` strong refs for **every** block ("main chain + forks"). That alone pins the whole chain in RAM — the lazy list would have saved ~nothing (measured: boot RSS 47.8 MB with the pin vs 40.9 MB without, at 7k blocks).

**Refactor (semantics-preserving, not a rule change):**
- Main-chain blocks are now keyed `hash → height` in `_main_height` and resolved through the lazy list (`self.blocks[height]` — DB-backed).
- Fork/orphan blocks keep strong refs in `_block_index` (they exist only in memory).
- Reorg pop **pins** each popped block (`_pin_fork_block`) so forks of abandoned chains can still attach — exactly the old behavior.
- Reorg apply / Path-A append promote blocks back to height-keyed (`_index_main_chain`, drops the strong ref).
- Rollback rebuilds `_main_height` from the `old_blocks` snapshot.
- `_handle_fork`'s two lookup sites go through `_resolve_known_block(hash)`: strong ref first, then height → lazy list, with a content check (`blocks[height].header.hash == hash`) guarding the invariant.

**Invariant:** `hash → height` holds only while that block sits at that height on the active chain; every mutation path maintains it. Fork/reorg tests (`test_fork_choice_longer_chain_wins`, `test_reorg_moves_utxo_set`) pass in both modes. One test assertion was updated from an internal-dict check (`hash in engine._block_index`) to the semantic equivalent (`engine._resolve_known_block(hash) is not None`) — the test itself mines a1/b1 in the same second, producing identical blocks, so the old check was verifying a1's entry either way.

## 5. Seam map (audit-first, classified)

`testnet.py` (~45 sites):
| Pattern | Sites | Class |
|---|---|---|
| `self.blocks = []` / `LazyBlockList(store)` | init | storage-lane init |
| `self.blocks.append(...)` (genesis) | mine_genesis | **write-through** (consensus appends ride the same path) |
| `self.blocks = self.consensus.blocks` | apply_peer_blocks, P1 adopt | no-op (same wrapper object) |
| `len(self.blocks)` as height | ~20 sites (info, mine, since, work, guard, load-log, main) | O(1) count — **cache-hit ok** |
| `blocks[-1]` tip | ~12 sites | **cache-hit ok** (window) |
| `blocks[0]` genesis | info, genesis guard | cache/DB |
| `blocks[-61:]`, `[-50:]`, `[-21:]` | hashrate est, messages, shadow | **cache-hit ok** |
| `blocks[height]` | get_block, block endpoint | **needs query** on miss (prefetch 64) |
| `blocks[start:start+64]` | blocks/since batches | **needs query** |
| `enumerate(blocks)` full scans | get_address ×2, miner stats | **needs query, streamed** (chunked, RSS-flat) |
| `reversed(blocks)` | retarget (via blockchain.py) | Sequence protocol + LRU prefetch |
| `self.blocks` in `_snapshot_resync` | standby | query + swap |

`quartz/consensus.py` (~46 sites):
| Pattern | Sites | Class |
|---|---|---|
| `self.blocks = blocks` | init | wrapper identity |
| `len`/`[-1]` (height/tip) | properties | O(1)/cache |
| `blocks[-21:]`, `reversed(blocks)` | retarget controllers | cache / reverse iteration |
| `blocks[-MAX_REORG_DEPTH:]`, `blocks[i]`, `[fork_index+1:]` | fork checks | cache/query mix |
| `enumerate(self.blocks)` | UTXO rebuild, init index | **streamed** |
| `blocks.append(block)` | accept, reorg apply | **write-through** |
| `blocks.pop()` | reorg undo | **DB tip delete + pin** |
| `blocks[:] = old_blocks` | reorg rollback | **DB full rewrite** |
| `list(self.blocks)` | reorg snapshot | materialize (rare, documented spike) |
| `_block_index` lookups ×2 | fork parent resolution | resolved via `_main_height` (§4) |

Wire-format boundaries: `/api/v1/snapshot` (sqlite exports the chain.json shape — byte-identical, §7), `/api/v1/blocks/since` (same code path, reads through the wrapper), everything else untouched.

## 6. Invariants verified

Migration (`migrate-chain-json.py`) on the real chain, all green:
- block count 7032 = source count; **every block round-trips byte-exactly** (disk-dict compare, all heights)
- genesis hash + tip hash identical; balances identical (17 entries, digest `e634ea5c…`); supply identical
- fresh-chain supply formula **50 + 42×7031 = 29,535,200,000,000 sats → MATCH**
- known_miners (as sets), difficulty (13), mempool/pending/synthetic counts identical
- peak RSS during migration: 50 MB (dominated by `json.load` itself); import ~0.1 s

Tests (new, 22): lazy-list semantics (negative index, slices, `len == height+1`, append/pop/slice-assign, iteration, `reversed`, cold-start), write-through durability (reopen DB), UTXO-table ↔ consensus-rebuild cross-check, **json→sqlite migrate-boot-compare** (fingerprint equality: height/best_hash/genesis/balances/supply/difficulty/miners + blocks/since wire dicts), snapshot export shape = chain.json writer shape, **raw-header stash round-trip** (adopt → persist → reload → CrystalHash PoW replay passes; blocks without stash stay stash-free), boot auto-migration (chain.json untouched, byte-verified), json mode never creates chain.db, invalid mode rejected, consensus-through-lazy-list (append/rollback/full-scan/coinbase_wins).

## 7. Wire-format proof (the Pi must not notice)

Scratch boots on the same 7048-height data, every `/api/v1` response captured:

- **`/api/v1/snapshot`: byte-identical** between json mode (file serve) and sqlite mode (DB export) — same key order as the chain.json writer, same `indent=2`.
- **Byte-identical**: `/info`, `/blocks/since/0`, `/address/…`, `/miner/…/stats`, `/block/0`, `/block/5`, `/mesh/edges`, `/miners`, `/miners/active`, `/nodes`, `/messages`, `/blocks/recent`, `/mining/verify-stats`, `/dev-fund`.
- Two explained diffs, both inherited json-mode nondeterminism, not port artifacts:
  1. `blocks/since` at tip: `known_miners` array order — json mode serializes a **set** (PYTHONHASHSEED-randomized; differs between any two boots of ANY mode). Consumers parse it into a set.
  2. `/nodes/adjustments`: runtime log `ts` timestamps (differ between any two boots).

## 8. RSS / boot-time numbers (headline)

Same data (7,049 blocks), scratch instances, `QUARTZ_NO_MINER=1`, RSS via `/proc`:

| Mode | Boot time | RSS @ boot | RSS after full-chain scans¹ | Snapshot serve |
|---|---|---|---|---|
| json (legacy) | 0.41 s | 62.6 MB | 70.4 MB | 0.02 s (file read) |
| **sqlite (pre-migrated)** | 0.41 s | **48.2 MB** | **62.5 MB** | 0.13 s (export) |
| **sqlite (auto-migrate at boot)** | 0.41 s | **48.2 MB** | **62.5 MB** | 0.14 s |

¹ worst case: `/blocks/since/0` (full 7k-block materialization) + full address scan.

- **−14.4 MB RSS at boot (−23%)** on the live chain size, same boot time. Interpreter+imports baseline is ~29 MB, so the storage-layer delta is ~62% of what json mode stores.
- **The real win is the growth curve**: json mode holds every Block object forever (**+3.6 KB/block**); sqlite mode is flat (1024-block LRU + 2000-block window ≈ 3 MB, plus ~0.1 KB/block of index entries). Projection at 100k blocks: json ≈ 370 MB (plus runtime caches) vs sqlite ≈ 50 MB. On a Pi Zero 2 W (512 MB): comfortable today, and stays comfortable as the chain grows.
- In-process breakdown: bare interpreter 12.3 MB → +testnet imports 29.5 → +store/state 30.1 → **+full streaming scan (7,049 blocks) 35.2 MB**.
- Disk: chain.db 4.9 MB vs chain.json 7.97 MB; write amplification per save drops from a full 8 MB rewrite to a ~KB block row + ~100-row state transaction.

## 9. Test counts (final code state)

| Suite | Result |
|---|---|
| Full suite, json mode | **384 passed**, 1 failed = `test_build_block_template` (documented pre-existing, identical on untouched main) |
| Full suite, `QUARTZ_STORAGE=sqlite` | **384 passed**, same single pre-existing failure |
| New storage tests | 22/22, both modes |

Pre-existing flake found during validation: `test_message_confirmation.py::test_backlog_drains_over_blocks` (`assert total == 30` got 31) — **reproduces on untouched main** (verified in a clean worktree), timing-sensitive message-attachment race, not a port regression.

## 10. Rollout plan (Norman)

1. **Deploy**: put the branch's `testnet.py` + `quartz/` on the seed (normal deploy flow), add `QUARTZ_STORAGE=sqlite` to `quartz-testnet.service` env, restart. Boot auto-migrates `/srv/quartz-node/testnet-data/chain.json` → `chain.db` in place (sub-second for 7k blocks; chain.json is kept untouched as the rollback lane). Boot-clamp/boot-restore difficulty policy is identical in both lanes.
2. **Soak tonight**: watch journal for `🗄️ Migrated`, `📦 Loaded … [sqlite:]`, `⚠️ chain save failed` (should stay silent), height/tip continuity vs `/info`, mesh submits adopting normally (P1 raw-stash path is preserved — actually strengthened).
3. **Rollback lane**: set `QUARTZ_STORAGE=json` + restart — only valid while chain.json is still current (it stops updating in sqlite mode); otherwise pull a fresh snapshot (`/api/v1/snapshot` from the sqlite node is byte-compatible) and boot json on it.
4. **Standbys/gateways (Pi)**: flip later at leisure — same auto-migration applies to baked chain.json on first sqlite boot. Code is standby-complete: snapshot resync imports into a temp DB and swaps atomically; genesis-mismatch archives a checkpoint-copy of the stale DB and follows the reset.
5. **`tools/build-pi-bundle.sh` follow-up (do NOT need to change now)**: the script bakes `chain.json` into fresh installs (line 33-36). That still works — first sqlite boot migrates it automatically. Follow-up when convenient: bake `chain.db` instead (smaller bundle, no first-boot migration), or both during a transition window.

## 11. Risks & notes

- **Reorg materialization**: `list(self.blocks)` in reorg rollback materializes the full chain (~14 MB objects at 7k blocks, transient) — rare event, bounded by MAX_REORG_DEPTH=2016 for the DB rewrite itself. No reorg was observed on this network; the path is test-covered.
- **Explorer scans are I/O-bound in sqlite mode**: full-chain scans (address history, miner stats) stream from the DB (~1-2 s at 7k blocks vs in-memory in json mode). Boot does one such scan (coinbase_wins) — that's inside the 0.41 s measured boot. Hot paths (tip ops, templates, retarget windows, recent blocks) are pure RAM.
- **Snapshot export consistency**: an export running while a block lands may include it mid-stream (json mode serves an atomic file). Standby consumers already tolerate growing chains; no consumer change needed.
- **Pre-existing data quality (flagged, not touched)**: the live chain carries **25 broken prev-hash links** (heights 2423-5735) inherited via the documented 2026-12-11/12 "trust-the-whole-snapshot" sync fallback. Migration preserves them bit-exactly (db == source is the invariant); reported as a warning by the migration tool. Norman may want a follow-up on whether to care.
- **Runtime caches unchanged**: `_p1_templates`/`_served_jobs` (12k cap), `miner_stats`, `relay_edges`, auth challenges still live in RAM in both modes — the live seed's RSS beyond boot is dominated by those, not storage.
- **Stale node killed during validation**: a leftover standby process from an earlier session (cwd `/tmp/qz-repro2`, deleted) was squatting on port 21199 and syncing from the seed — killed to free the port. Worth a `pgrep -af testnet.py` sweep for other zombies.
- `synchronous=NORMAL` (WAL) trades a last-transaction risk on power loss for speed; blocks are committed per-append, state per save cycle — strictly better durability than the 30 s async chain.json rewrite it replaces.

## 12. Artifacts

- Branch `sqlite-storage-port`: `testnet.py`, `quartz/sqlite_store.py` (new), `quartz/consensus.py`, `scripts/migrate-chain-json.py` (new), `scripts/measure-scratch-boot.py` (new), `tests/test_sqlite_storage.py` (new), `tests/test_consensus.py` (1 assertion), this doc.
- Scratch environment (reproducible): `/tmp/qz-scratch/{json,sqlite,automigrate}` — endpoints captured under `/tmp/qz-scratch/out-*.json`, measurements in `/tmp/qz-scratch/measurements.json`.
