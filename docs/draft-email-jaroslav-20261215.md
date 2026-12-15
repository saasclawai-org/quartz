# Draft email to Jaroslav — 2026-12-15 (Review 03 response)

Subject: Re: Engineering Review 03 — all findings confirmed, P0 corrections shipped, testnet reset executed

Jaroslav,

Thank you for Review 03 — this was the most consequential pass yet, and every finding reproduced on our side exactly. Below is what we did with it.

## 1. Your decision request #1 — the historical corruption is confirmed and explained

We preserved the seed journal for the full incident window (Dec 11 20:00 → Dec 13 01:00 UTC, 87,805 lines) and mined it for all 25 excluded blocks:

- **All 25 exclusions are concurrent sibling acceptance races.** 24 race events: 23 doubles and one triple (three blocks accepted simultaneously at 12-12 10:55:30). Each event shows the adjacent, silent validation prints at the same height in the same journal second — the tip-path double-accept signature.
- **All 25 pairs are genuinely distinct candidates** — different coinbase addresses and different transaction sets in every pair. These are real fleet mining races, not mesh-relay duplicate submissions. (Nonce coincidences in 10/25 are a difficulty-4 scan artifact.)
- **All 24 events fall between Dec 11 21:44:29 and Dec 13 00:24:38 UTC — entirely before the December 13 adoption lock shipped (~11:03–11:17).** The last excluded block is 00:24:22/38; the quiet gap before the lock is consistent with low overnight hashrate (the race needs near-simultaneous sibling finds).
- One additional mechanism detail your report implied: the racing losers were not merely appended out of order — they ran apply_block before orphaning, so their coinbase/tx effects hit state. That is what makes the 1,050 QZ drift a state-level issue, not just a list-order issue.

So: yes — the December 13 adoption synchronization explains the historical corruption, and your engine-level reproducer proves the deeper point that the lock at the HTTP layer was the wrong place for the guarantee.

## 2. Your P0 corrections — all implemented and deployed

- **Engine-level serialization (your §04 P0-1).** `ConsensusEngine` now carries one re-entrant state lock; the entire validate → apply → append span is atomic per `accept_block` call across every caller (HTTP submits, the seed's own miner, peer sync). Your reproducer now behaves exactly as your locked variant: second sibling rejected with "fork has less work", chain stays intact. We kept your caveat in the code: any future move of PoW prechecks outside the lock must recheck parent, difficulty and UTXO-dependent rules at commit.
- **Persistence atomicity and recoverability (your §04 P0-2).** Restart now verifies contiguous parent links by recomputing SHA-256 over each stored header blob and refuses to serve work on any breach. Derived balances carry a dump-height anchor and the boot path replays any span the last state dump missed (crash window). The state tables are warm-start hints; the block list is canonical.
- **Reorg accounting (your §04 P0-3).** The rollback loop now reverses v2+ coinbase credits (address-script outputs credited by `_update_balances`), which was the exact gap you flagged in consensus.py:1307-1365. Regression test: a higher-work fork with different payouts leaves balances identical to a fresh canonical replay of the winning chain.
- **Controller integration (your §05).** Boot difficulty is now chain-derived by one shared function used after accepts and after reorgs — the boot clamp (force-13), the QUARTZ_PEERS boot-restore, and the post-load warm-up hold are retired. Restart and replay now land on the same difficulty state by construction. Timestamp validation is chain-relative: a header may not lag its parent by more than 120 s and never more than 2 h ahead of wall clock. The freeze guard is now a specified fixed-step rule: −1 bit per 60 s while the tip is older than 10× the target, clamp [1, 32] — no shape-dependent floor — and it has its own unit tests. We agree the trigger is unavoidably wall-clock (a stall is the real-time absence of blocks); the response is fixed-step and chain-visible.
- **The stale consensus test** — updated to v3 height-commitment semantics as you recommended, not reverted.

Your acceptance gates are implemented as a regression suite (concurrent siblings on both storage backends, duplicate-submission idempotency, forced-failure reconciliation, reorg replay equivalence, dump/load anchor round-trip, tamper detection). Full suite: 419 passing, including your audit script as a permanent regression harness.

## 3. Your decision request #2 — testnet reset executed

We took your recovery advice ("do not silently rewrite history; agree on a testnet reset or a documented recovery policy") and Norman chose the reset:

- The old chain is archived intact: the frozen snapshot you audited, the pre-reset chain.db (SHA-256 recorded), the full incident journal, and your Review 03 package all live in a dated backup directory.
- The reset happened today at 16:55 UTC. New genesis: `00006397915cfa92b142b04f6bc6150ecf73bd9271e13000299b8a8576e822b7`. The new chain carries the new difficulty controller from block 0, chain-relative timestamps, and the engine-level lock from genesis.
- Our standby reference node re-bootstrapped from the seed snapshot and agrees on the new genesis — the independent-node replay gate is live on our side, and we would like your node to do the same as the acceptance pass for this phase.
- One honest follow-up from the reset: our new integrity refusal fires before the standby's genesis-mismatch auto-resync, which left the standby crash-looping on its stale local copy until we cleared it manually. The refusal should chain into peer resync when peers are configured. We will fix that ordering next — your §04 "on restart, reconcile before serving work" gate caught a real operational edge we had not considered.

## 4. Your decision requests #3 and #4 — agreed on both

- The per-identity cap stays what it honestly is: transparent operational policy, not consensus-level fairness. Your table (4 identities = 100% of expected hourly output) is exactly the hole the costly-identity design (registration bonds) closes; that spec is queued behind consensus integrity, which is now done.
- No hardware-exclusive mining claims and no partial/orphan rewards until the trust model and deduplication are proven. The eFuse/HMAC gate stays shipped as attribution infrastructure, not as an access permission.

## 5. What we would value next

A Review 04 pass over the new chain would be the natural acceptance gate for this phase: independent replay from the new genesis (snapshot at `https://quartzchain.net/api/v1/snapshot`), the concurrency gates against the locked engine, and your read on the difficulty controller's descent from 16 back to the fleet equilibrium now that its inputs are purely chain data.

Thanks again — the review-then-reproduce-then-fix loop between us has materially hardened the engine. The chain you will replay next is the first one where the accounting and the hash-linked history are the same thing by construction.

Best regards,
Norman
