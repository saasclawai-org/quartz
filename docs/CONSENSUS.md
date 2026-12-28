# Quartz Consensus — design direction

**Status:** RECOMMENDED 2026-12-12 (Norman-directed into docs). Implementation
rides the roadmap: P2 (PUF + quarries) → P3 (gossip + fork choice) → compiled
reference node → mainnet.

## The one-line design

PoW for blocks, PUF for identity, quarries for governance, heaviest-chain
for forks — and the $3-board invariant outranks every choice here.

## Block production — PoW (CrystalHash), unchanged

PoS would price out the $3 board: stake is a capital gate, and the thesis
dies the moment participation costs capital. PoW also keeps block
production a fair lottery — no validator set to capture, no minimum stake.

## The Sybil defense — PUF attestation (P2)

> **Status (December 2026): not enforced.** The firmware computes a per-block attestation but does not send it, and no node checks it. The live testnet relies on a registration gate plus submit limits, which restrict who may submit without proving hardware. A cluster-based Sybil defense (boards vouching for each other over radio, coordinators that never mine) is being designed.

The real innovation layer is not the mining algorithm — it is hardware
identity. In vanilla PoW, hashrate centralizes (ASICs win). In Quartz,
mining is bounded by hardware identity:

    one attested board = one miner

Attack cost stops being "rent hashrate for an hour" (Bitcoin's reality)
and becomes "acquire + provision thousands of boards with silicon keys,
registered on-chain" — a materially different security model.

**The honest trade:** hardware-bound mining is not permissionless like
Bitcoin. Joining requires an attested device; the P2 quarry registration
(owner key + device fingerprints on-chain) is the permissioning gate.
Deliberate — the whitepaper states it as a feature.

## Fork choice — heaviest accumulated chain (P3)

Standard, simple, correct. Plus checkpoints at milestones for deep-reorg
protection.

## Difficulty — the work-rate controller

Proven 2026-12-12: shadow-tested with 1,671 decisions before promotion,
rollback lane intact (QUARTZ_DIFF_CONTROLLER=count), held its bands
through the fleet's worst chaos.

## What we are NOT doing

- **PoS / DPoS** — capital gate + plutocracy; both break the $3-board
  thesis, and governance-by-stake hands the machine economy to coin
  holders
- Block-DAG structures (GHOST/Kaspa-style) — overkill at fleet scale

## Node registry — two layers, two jobs

**Visibility layer — anonymous beacons (today's, kept identity-free):**
node_id + role + height + protocol version, self-reported, expiring, no
identity. The graph stays a live map of the fleet. The privacy call
stands.

**Governance layer — P2 quarries (device-key-signed, on-chain):** attested
boards register from their silicon keys — the economic identity and the
one-device-one-vote foundation. Infrastructure stays off-chain; economic
actors go on-chain. Never merge the two: anonymity for visibility,
signatures for governance.

**Verifiable beacons:** a beacon claiming a height must be checkable
against the actual chain — self-reported data becomes validated data.

## Migration path

Already the roadmap: P2 (PUF + quarries) → P3 (gossip + heaviest-chain —
the seed becomes just a well-connected peer, no coordinator) → compiled
reference node (client diversity) → mainnet under the three-tier process
(docs/PROTOCOL-CHANGES.md). Each step removes one coordinator assumption.

## Governance hook (far-future, P3+)

The quarry registry can become the governance layer: registered,
PUF-attested devices signaling protocol votes — one-device-one-vote,
Sybil-resistant by hardware. Speculation parked in ROADMAP §8.
