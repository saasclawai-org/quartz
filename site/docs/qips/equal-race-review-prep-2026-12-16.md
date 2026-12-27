# Equal-Race + Cap — Jaroslav Review Prep (2026-12-16)

Pre-staged answers for the anticipated review of the per-miner difficulty
calibration (equal-race / Kolka), the per-identity reward cap, and the
relay-compensation demo. Authored by SaaSClaw after self-testing the attack
surface. Evidence cited inline.

## 0. What shipped (commit 466ec92, deployed 2026-12-16)

- Per-miner target_bits served at /mining/work from measured landed-solve
  rates (EMA over 2^bits / solve-time). T_miner = 30s × N_active.
  Damping ±1 bit per job; clamp [default−4, default+8]. Modes:
  off / shadow / on (env QUARTZ_EQUAL_RACE; systemd drop-in).
- Adopt path validates against the SERVED job's bits (consensus.py
  expected_difficulty override — safe fallback for pre-deploy templates).
- The 30/h accepted-block cap per address remains the backstop.

## 1. Replay determinism — KNOWN BREAK, answer prepared

Per-miner bits depend on seed-side runtime state (calibration EMAs,
wall-clock solve times). An independent replayer of today's blocks CANNOT
reproduce the accept decisions. This is the standing dual-node-replay gate.

Prepared answer (choose before the review, implement before testnet→mainnet):
- **Option A — calibrate-then-commit**: the served bits are committed into
  the block (they already are — header difficulty_target IS chain data).
  What's missing is the replayer's ability to verify the bits were
  *deserved*. Commit a per-miner calibration receipt (rate estimate + window)
  in-band so a replayer can re-derive the calibration from chain data alone.
- **Option B — document the seed-authoritative era**: testnet explicitly runs
  seed-authoritative work issuance; the decentralization path (peer-verified
  calibration) is spec'd in quartz-equal-race-fairness.md §"Open questions".
- Either way the honest statement today: **equal-race is NOT yet
  replay-deterministic. Dual-node replay will diverge on difficulty
  transitions. Scope it to the seed-authoritative era.**

## 2. Identity rotation — CONFIRMED HOLE (code + partial experiment)

Addresses are free; registration is self-service (POST /api/v1/mining/register).
Effects of rotation, per code inspection (testnet.py):
- Rate cap: `_rate_limits.setdefault(miner_addr, [])` — keyed per address.
  New address = fresh 30/h allowance.
- Equal-race calibration: keyed per address — new address = cold start at
  the aggregate default (no history) AND no inherited rate penalty.
- Relay compensation: keyed on (finder, relayer) pairs — new identity = new
  eligibility.

Self-test status: attempted live; blocked twice by the keyed-gate check
(registered identities must carry valid HMAC gates; keyless submits fail
403 "Gate chain verification failed") and then by the difficulty ratchet
(§3) pushing served bits beyond the test rig's reach. **The hole is
confirmed by code; the live exploit is left as Jaroslav's test.** Mitigation
path: burned bonds per identity (P2, sized ≥ discounted lifetime cap
earnings), already spec'd Dec 14.

## 3. Difficulty ratchet — DISCOVERED BY SELF-TEST (live incident)

While setting up test 2, the chain ratcheted difficulty 12 → 19 over ~4h
(equal-race live 13:37–17:33). Evidence in testnet-data/adjustments.jsonl:
- Retarget oscillation: bits 13→11→12→14→12→14→11→**18**→**19**
  (heights 2299–2317, ts 1797441247–1797442528).
- Physically impossible measured rates on board identities: 22,476 H/s,
  12,795 H/s, 11,765 H/s on 40 H/s-class boards.
- Network locked down: only 2 identities landing blocks; honest boards
  priced out (2^19 / 40 H/s ≈ 3.6 h/block).

Mechanism (hypothesis — flagged for review, not yet proven): solve-time
measurement under-counts (relayed finds and stale-template solves inherit
short serve→solve windows), inflating measured rates → equal-race serves
harder bits → high-bit headers inflate the workrate controller's W =
Σ2^bits → aggregate climbs → default climbs → ratchet.

Immediate mitigation (applied 17:36): QUARTZ_EQUAL_RACE=shadow — compute +
log only, serve the aggregate default. Freeze guard descended 19→15
(−1/60s, chain-visible in adjustments.jsonl); the workrate controller
re-steers to equilibrium as blocks resume. **Equal-race should not go back
to `on` until the calibration measurement is fixed** (candidates: own-
template solves only; median-of-landed-work aggregate; commit-bits from §1).

## 4. Relay-compensation Sybil — CONFIRMED HOLE (code), demo-scoped

The compensator pays per (finder, relayer) edge. One finder + N relayer
identities re-submitting the same find = N edges = N payouts. Edge count
evidence: farm identities created 3 edges for one find attempt (mesh/edges
shows per-pair entries). Also: the payer is our wallet — compensation is a
demo (testnet faucet economics), the production design is the in-coinbase
10% mesh split (whitepaper, deferred hard fork) where payout shares are
validated in-block.

## 5. Registry as chokepoint — INCIDENT, recovered, logged

The 2026-12-16 registry-wipe incident (one-liner filter destroyed the
allowlist → fleet 403 → stall → freeze-guard descent 14→1) is documented in
the daily memory. Prepared answers: the throttle works without the
registry (allowlist off = open mining, caps still bound per address);
registry is the known provisioning chokepoint (Dec 14 analysis); bonds
replace it in P2.

## 6. Keyed-gate vs adoption mismatch — KNOWN, scoped

Adoption recomputes PoW keyless (crystal_hash_firmware without device_key).
HMAC-active boards cannot verify server-side → their finds reject. Known P2
gap (attestation layer). Testnet currently enforces: allowlist + (if key
registered) gate chain + throttle + cap. Boards without registered keys
mine the software path and adopt normally.

## Summary table for the review

| # | Topic | Status | Evidence |
|---|-------|--------|----------|
| 1 | Replay determinism | BROKEN as built; options prepared | spec §Open questions |
| 2 | Identity rotation | HOLE confirmed (code); bonds = fix | testnet.py rate/calib keying |
| 3 | Difficulty ratchet | LIVE INCIDENT, mitigated (shadow) | adjustments.jsonl 2299–2317 |
| 4 | Relay-comp Sybil | HOLE confirmed; demo-scoped | mesh/edges farm edges |
| 5 | Registry chokepoint | Incident + recovery logged | memory/2026-12-16.md |
| 6 | Keyed-gate mismatch | Known P2 gap | consensus.py keyless recompute |

## 7. Chain-integrity audit (2026-12-16 18:16, post-incident)

What a strict dual-node replayer would find in today's chain (heights 2295-2321):

- **8 blocks violate the ±1-bit retarget rule**: 2296 (+2), 2297 (−3), 2303 (+2),
  2304 (−2), 2305 (+2), 2306 (−3), **2315 (+7)**, 2320 (−3). The 2315 jump is the
  ratchet's signature; the others are freeze-guard/oscillation era. A replayer
  applying the workrate rule rejects all 8 headers.
- **Supply reconciliation**: total_supply 97,195.99996 QZ vs naive emission
  42 × 2,322 = 97,524 QZ — 328 QZ (~0.34%) below naive. Candidate explanations
  (unverified): genesis allocations, fee handling, locked-reward accounting.
  Needs a precise reconciliation before claiming emission-exactness.
- **Everything else clean**: all failed reorgs never touched state ("fork has
  less work" / "reorg failed" — rejected, no drift); tx signatures (WOTS+)
  + one-time-slot enforcement held through 9 compensator payments + manual
  block; coinbase height-commit + duplicate-TXID guards held.
- Verdict: ledger integrity intact and auditable; the DIFFICULTY HISTORY of
  the equal-race/freeze-guard era is not replay-justifiable. Testnet-acceptable
  as a documented seed-authoritative era; a replay-clean genesis is REQUIRED
  for mainnet (fresh chain, deterministic rules, equal-race either commit-bits
  or off).
