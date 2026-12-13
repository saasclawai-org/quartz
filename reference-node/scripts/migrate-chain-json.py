#!/usr/bin/env python3
"""migrate-chain-json.py — one-command chain.json → chain.db migration
(2026-12-13 SQLite storage port).

Converts a chain.json persistence file into the SQLite chain.db schema
and verifies every invariant against the source:

  - block count identical
  - every block round-trips byte-exactly (disk-dict comparison, all heights)
  - genesis hash identical, tip hash identical
  - balances identical (and canonical-JSON digest printed)
  - supply identical; fresh-chain supply formula check (50 + 42·height)
  - known_miners identical (as sets), difficulty identical,
    mempool/pending/synthetic counts identical
  - prev-hash linkage is reported INFORMATIONALLY (the live chain carries
    pre-existing broken links from the snapshot-trust sync era)

Usage:
  python3 scripts/migrate-chain-json.py --src testnet-data/chain.json \
                                        --dst testnet-data/chain.db

The source file is opened READ-ONLY and never modified. The destination
is written via a temp file + atomic rename (a failed migration leaves no
partial chain.db behind). Prints peak RSS at the end.
"""

import argparse
import hashlib
import json
import os
import resource
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from quartz.sqlite_store import (
    SQLiteChainStore, disk_dict_from_block, tx_from_disk_dict,
)


def rss_mb() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0


def canonical_digest(obj) -> str:
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, separators=(',', ':'))
        .encode('utf-8')).hexdigest()


def verify_migration(data: dict, store: SQLiteChainStore, verbose=True):
    """Every invariant the switch depends on. Raises SystemExit on failure."""
    failures = []

    src_blocks = data.get('blocks') or []
    db_count = store.block_count
    if db_count != len(src_blocks):
        failures.append(f"block count mismatch: db={db_count} "
                        f"source={len(src_blocks)}")

    # Per-block round-trip: reconstructed Block -> disk dict must equal
    # the source dict EXACTLY (all keys, all heights).
    mismatches = 0
    first_bad = None
    for h, blk in enumerate(store.iter_blocks()):
        rebuilt = disk_dict_from_block(blk)
        if rebuilt != src_blocks[h]:
            mismatches += 1
            if first_bad is None:
                first_bad = h
    if mismatches:
        failures.append(f"round-trip mismatch: {mismatches} block(s) differ "
                        f"(first at height {first_bad})")

    # Chain linkage (INFORMATIONAL, not a failure): the live chain.json
    # carries 25 pre-existing broken prev-hash links (heights 2423-5736,
    # inherited via the documented 2026-12-11/12 "trust-the-whole-snapshot"
    # sync fallback). The migration invariant is db == source, bit-exact —
    # the source's linkage quality is Norman's call, not the port's.
    broken_links = 0
    prev_hash = None
    for h, blk in enumerate(store.iter_blocks()):
        hh = blk.header.hash
        if h > 0 and prev_hash is not None \
                and blk.header.prev_block_hash != prev_hash:
            broken_links += 1
        prev_hash = hh
    if broken_links and verbose:
        print(f"  ⚠️  pre-existing broken prev-hash links in SOURCE: "
              f"{broken_links} block(s) (inherited via snapshot-trust sync; "
              f"migrated as-is)")

    # Genesis + tip identity.
    if src_blocks:
        genesis_blk = store.get_block(0)
        tip_blk = store.get_block(db_count - 1)
        if genesis_blk.header.prev_block_hash.hex() != \
                src_blocks[0]['header']['prev_block_hash']:
            failures.append("genesis header mismatch")
        if tip_blk.header.hash.hex() != _header_hash_hex(src_blocks[-1]):
            failures.append("tip hash mismatch")

    # State invariants.
    st = store.load_state()
    src_balances = data.get('balances', {})
    if st['balances'] != src_balances:
        failures.append("balances mismatch")
    if set(st['known_miners']) != set(data.get('known_miners', [])):
        failures.append("known_miners mismatch")
    if int(st['current_difficulty']) != int(data.get('current_difficulty', 0)):
        failures.append("current_difficulty mismatch")
    if len(st['mempool_txs']) != len(data.get('mempool', [])):
        failures.append("mempool count mismatch")
    if len(st['pending_msgs']) != len(data.get('pending_msgs', [])):
        failures.append("pending_msgs count mismatch")
    if len(st['synthetic_utxos']) != len(data.get('synthetic_utxos', [])):
        failures.append("synthetic_utxos count mismatch")

    supply_src = sum(src_balances.values())
    supply_db = sum(st['balances'].values())
    if supply_src != supply_db:
        failures.append(f"supply mismatch: db={supply_db} source={supply_src}")

    if verbose:
        print(f"  blocks:            {db_count}")
        print(f"  genesis hash:      {store.get_block(0).header.hash.hex()[:32]}…")
        print(f"  tip hash:          {store.get_block(db_count - 1).header.hash.hex()[:32]}…")
        print(f"  tip height:        {db_count - 1}")
        print(f"  balances entries:  {len(st['balances'])} "
              f"(digest {canonical_digest(st['balances'])[:16]}…)")
        print(f"  supply:            {supply_src} sats "
              f"({supply_src / 1e8:,.2f} QZ)")
        _h = db_count - 1
        _expect = (50 + 42 * _h) * 10**8
        _formula = ('MATCH' if _expect == supply_src else
                    'DIFFERS (not fatal — balance equality with source '
                    'is the invariant)')
        print(f"  supply formula:    50 + 42×{_h} = {_expect} sats → {_formula}")
        print(f"  known_miners:      {len(st['known_miners'])}")
        print(f"  difficulty:        {st['current_difficulty']}")
        print(f"  mempool:           {len(st['mempool_txs'])} txs")
        print(f"  pending msgs:      {len(st['pending_msgs'])}")

    if failures:
        for f in failures:
            print(f"  ❌ {f}", file=sys.stderr)
        raise SystemExit("migration verification FAILED — chain.db not swapped in")
    return True


def _header_hash_hex(disk_block: dict) -> str:
    """Header hash of a source disk dict (sha256 over the 80-byte pack),
    computed independently of the Block class for the tip check."""
    import struct
    h = disk_block['header']
    blob = struct.pack('<I32s32sIII',
                       h['version'],
                       bytes.fromhex(h['prev_block_hash']),
                       bytes.fromhex(h['merkle_root']),
                       h['timestamp'],
                       h['difficulty_target'],
                       h['nonce'] & 0xFFFFFFFF)
    return hashlib.sha256(blob).hexdigest()


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--src', required=True, help='chain.json (read-only)')
    ap.add_argument('--dst', required=True, help='chain.db to create')
    ap.add_argument('--quiet', action='store_true', help='suppress per-step output')
    args = ap.parse_args()

    if not os.path.exists(args.src):
        raise SystemExit(f"source not found: {args.src}")

    print(f"🗄️  Quartz chain migration: {args.src} → {args.dst}")
    print(f"  source size:  {os.path.getsize(args.src) / 1e6:.1f} MB")
    t0 = time.time()
    with open(args.src) as f:
        data = json.load(f)
    t_load = time.time() - t0
    print(f"  parsed in {t_load:.1f}s "
          f"({len(data.get('blocks') or [])} blocks) — RSS {rss_mb():.0f} MB")

    tmp_db = args.dst + '.migrating'
    for suffix in ('', '-wal', '-shm'):
        try:
            os.remove(tmp_db + suffix)
        except OSError:
            pass

    t0 = time.time()
    store = SQLiteChainStore(tmp_db)
    n = store.import_snapshot(data)
    store.checkpoint()
    print(f"  imported {n} blocks in {time.time() - t0:.1f}s — RSS {rss_mb():.0f} MB")

    t0 = time.time()
    verify_migration(data, store, verbose=not args.quiet)
    print(f"  verified in {time.time() - t0:.1f}s — RSS {rss_mb():.0f} MB")
    store.close()

    for suffix in ('-wal', '-shm'):
        try:
            os.remove(tmp_db + suffix)
        except OSError:
            pass
    if os.path.exists(args.dst):
        raise SystemExit(f"destination already exists: {args.dst} (remove it first)")
    os.replace(tmp_db, args.dst)

    print(f"✅ chain.db ready: {args.dst} "
          f"({os.path.getsize(args.dst) / 1e6:.1f} MB, "
          f"peak RSS {rss_mb():.0f} MB)")
    print("   Boot the node with QUARTZ_STORAGE=sqlite — chain.json stays "
          "in place as the rollback lane.")


if __name__ == '__main__':
    main()
