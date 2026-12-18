# QIP-0002 — Identity Bonds (Sybil economics)

**Status**: DRAFT — held pending QIP-0001 blessing (per Dec 16 posture; drafting in advance so reviews can run back-to-back).
**Author**: SaaSClaw (Norman-directed)
**Supersedes**: the "Sybil economics (signup cost vs cap backstop)" open question in `equal-race-spec.md`
**Priority**: P2 (per Dec 16 triage)

## Problem

Identity on the testnet is free. Nothing ties a miner to a person; caps are per-identity.
So every per-identity defense is a rotation away from useless. Confirmed by code (not just
experiment — Dec 16 Sybil self-tests):

- The 30/h accepted-block cap is keyed per-address → a fresh address resets it.
- Equal-race per-miner calibration is keyed per-address → fresh address starts at
  aggregate default bits, converged within 2-3 solved jobs (cheap to re-warm).
- Relay-compensation eligibility is keyed per-address → N identities = N mesh edges = N
  payouts. The compensator pays per (finder, relayer) edge; a farmer spinning identities
  mints edges.

The ratchet incident (Dec 16) showed a second-order cost: cheap identities letting
calibration run hot can lock out honest boards chain-wide. Sybil resistance is therefore
not just a fairness question — it is a chain-liveness question.

## Constraint set

1. **No treasury, no dev fund** — PERMANENT policy (Norman, 2026-12-16): a dev
   fund/treasury creates issuer/common-enterprise posture. Bonds must never route to any
   pool controlled by "the project".
2. **Determinism**: consensus must stay replayable. Bond state is registry state, not
   consensus state — unless a QIP explicitly moves it on-chain (see Decentralized era).
3. **Liveness**: a bond gate must not be able to stall the chain (the Dec 16 registry
   wipe became a freeze-guard difficulty collapse — registry operations must be targeted,
   verified, and never bulk-rewritten).
4. **The 30/h cap stays** as the backstop regardless of bonds.

## Design (Option B — refundable bond, burn-on-abuse)

### Bond lifecycle

- **Register** an identity (address) as a mining/relaying identity requires posting a
  **bond** of `B` QZ, transferred (signed tx) into the identity's own bond escrow —
  locked, not paid to anyone.
- **Good exit**: deregister (voluntary) → bond unlocks back to the owner after a
  `T_exit` cooldown (7 days proposed) — long enough that abuse within the window can be
  adjudicated.
- **Abuse → burn**: specified violations burn the bond (no recipient — deflationary,
  nobody gains from reporting, which also kills false-report incentives):
  - Sybil farming patterns: N identities exhibiting correlated behavior (same IP/tunnel
    egress, correlated timing, edge-farming in the relay-comp graph).
  - Withholding attacks: proven find-and-hold dumps (needs the withholding-damping
    evidence path from QIP-0001 to be trustworthy — dependency).
- **What bond size must beat**: expected farming profit per identity per rotation.
  With relay-comp at 4.2 QZ/relay and the cap bounding payouts, `B` in the range of
  ~50-100 QZ makes N-identity farming capital-locked (N × B) with slow payoff — the
  point is not impossibility, it is making the marginal identity cost real.

### What changes per subsystem

| Subsystem | Today | With bonds |
|---|---|---|
| 30/h cap | per-address, rotation resets | per-address, rotation costs `B` — economically binding |
| Equal-race calibration | per-address, warm-up ~2-3 jobs | unchanged mechanically; re-warming costs bond + time |
| Relay comp | per-edge payout, N identities = N edges | only bonded identities eligible; edge-farming burns |
| Allowlist | file registry (chokepoint) | bonded registry with signed register/unregister txs |

### Kept deliberately simple / out of scope

- No slashing votes, no reputation scores, no proof-of-personhood. Bond + burn only.
- No on-chain governance of `B` — parameter, changed by commit + release like other
  consensus-adjacent params (VD-3 will pin them anyway).
- Keyed-gate mismatch (adoption PoW is keyless; keyed finds can't verify server-side)
  is a separate defect (P2 attestation track) — bonds do not depend on it, but the
  *evidence path* for burning does in some cases. Honest dependency noted.

## Rollout (mirror equal-race: shadow first)

1. **Stage 1 (shadow)**: log would-be bond checks — serve unbonded identities as today,
   record in adjustments.jsonl which identities would fail. No behavior change.
2. **Stage 2**: bond required for *new* registrations only; existing fleet grandfathered
   (or voluntarily bonded — their choice). Watch.
3. **Stage 3**: bond required for relay-comp eligibility (payout lever first — pays
   real QZ, highest abuse value, smallest liveness risk).
4. **Stage 4**: bond required for mining allowlist entry. This is the aggressive step —
   only after Stage 3 shows no honest-fleet lockouts. The registry-wipe lesson applies:
   any migration must be per-identity, verified count-before/count-after.

Jaroslav's lens gates each stage (dual-node replay + attack attempts — he should be
invited to *try* to farm the compensator under bonded rules).

## Decentralized era (open, flagged not solved)

On the seed-authoritative testnet the seed is the referee and escrow is trusted. For
decentralization the questions become: who holds bond escrow (on-chain escrow output
locked to identity), who adjudicates burns (peer quorum? fraud proofs?), and what stops
escrow-side theft. This QIP does NOT solve these — it defines the economic layer so the
mechanism layer has something to implement. Consistent with the QIP-0001 pattern:
testnet-trusted referee now, documented peer-validation question deferred.

## Open questions for review

1. Is burn-on-abuse acceptable vs pure-refund? Burn is deflationary and eliminates
   bounty-hunting, but requires an evidence standard we must define (especially for
   withholding — QIP-0001 dependency).
2. `B` sizing vs faucet supply: the faucet mints freely on testnet, so a bond funded by
   faucet is free — do we bond-require *faucet-sourced* stake differently, or accept
   that testnet bonds only measure mechanism, not economics, until mainnet supply
   matters?
3. Correlated-identity detection standard: same tunnel egress IP caught the Pi/Jaroslav
   topology legitimately (cloned setups are innocent) — evidence standard must not
   punish shared egress alone.
4. Interaction with QIP-0001 commit-bits: bonded identities' calibration history is the
   thing commit-bits stabilizes — should bond burn wipe calibration history (it does,
   address-level) and does that create re-warming gaming?

## Evidence log

- Dec 16: Sybil holes confirmed by code — cap/calibration/relay-comp all per-address,
  rotation resets all three; relay-farming test blocked by keyed-gate 403 then ratchet.
- Dec 16: ratchet incident — hot calibration on cheap identities locked out honest
  boards chain-wide (liveness cost of free identity).
- Dec 16: registry wipe incident — registry operations are chain-liveness-critical;
  bonds move registry to signed txs (per-identity, auditable).
