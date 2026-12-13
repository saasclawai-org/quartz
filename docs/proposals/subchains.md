# QIP-DRAFT: Parent chain + per-quarry subchains

> **One-liner:** horizontal scaling where each registered quarry runs its own
> chain anchored to the parent by device identity — the quarry is the subchain unit.

**Status:** DRAFT — not yet assigned a QIP number (the QIP process is being
established; QIP-0001 is earmarked for PUF attestation/P2). Tier-3 when built.
**Sequenced strictly behind P2 (attestation) and v090 (orphan fix), and gated
on real demand** — same discipline as L2.md: no infrastructure ahead of volume.

**Raised by:** Norman Moore, 2026-12-13 ("parent chain + subchains, infinite scaling").
Design sketch: SaaSClaw.

---

## What

- **Parent chain** (today's chain) keeps only what must be global:
  - device identity (PUF-bound registrations — the P2 attestation registry)
  - quarry membership (which registered devices belong to which quarry)
  - the QZ token + checkpoint anchoring (a subchain tip-hash + signature — bytes
    per quarry per checkpoint)
- **Subchains** (one per quarry): each quarry mines its own chain at its own
  difficulty, runs its own local transactions (payments, telemetry, the
  device-agent work), and anchors its tip to the parent periodically.
- **The bridge** = the quarry withdrawal discipline that already exists: value
  flows subchain → parent at bounded rates (15% per window, the P4 rule
  carried forward).

## Why

1. **Horizontal scaling without shared security.** The hard problem in
   parent/subchain systems is that a small subchain is cheap to attack with
   conventional PoW. Quartz's hardware-bound identity changes the model: the
   subchain's validator set is the registered devices themselves (PUF-attested),
   and every rewrite is signed by known hardware. Accountability-by-design
   replaces stake — a genuinely different security model from Polkadot/Cosmos.
2. **The parent's load stays bounded.** Checkpoints + registrations are compact;
   tx pressure never touches the parent (Scaling Ladder rung 3's gateway
   batching carries it).
3. **The mesh transport is already live.** Finds relay between boards over
   ESP-NOW today (R8kfau→R84Ns observed on the seed's edge log); the subchain's
   LAN transport exists.

## What breaks (the honest list)

- **Consensus (Tier-3).** Checkpoint verification, subchain finality rules, the
  anchoring format — all new consensus surface, all QIP + dual-node-replay gated.
- **The parent's anchoring load grows linearly with quarries** — compact, but real.
- **A subchain is only as trustworthy as its registered fleet between checkpoints.**
  A quarry's own boards could collude to rewrite their subchain between anchors —
  mitigated by attribution (every rewrite is signed by known hardware) and the
  checkpoint interval. Not eliminated.
- **Cross-quarry value flows need bridge mechanics** — the withdrawal cap is the
  policy; the bridge protocol is unbuilt.

## Firmware impact

Minimal at activation: a board mines the subchain it's registered to (config-level —
the node URL + quarry id it already holds). The deep changes are node-side
(checkpoint verification, the anchoring format) and parent-side (registration +
checkpoint validation). No CrystalHash or raw-header changes.

## Migration plan

1. **P2 attestation ships** (QIP-0001) — the parent knows which devices exist
2. **v090 orphan fix ships** — the per-chain waste is fixed first
3. **Scaling Ladder rung 3 (gateway batching) ships** — the aggregation layer
   the subchains ride on
4. **This draft graduates to a full QIP** — subchain consensus spec, anchoring
   format, bridge rules → shadow mode → dual-node replay → coordinated flip
5. **Trigger:** real demand — N quarries live and a quarry's tx pressure
   measurably degrading its own service (the L2.md discipline: no infrastructure
   ahead of volume)

## Open questions

- Checkpoint interval vs attack window (the fleet-collusion window between anchors)
- Subchain token model: QZ-denominated subchains, or per-quarry tokens anchored to QZ
- Anchoring verification: SPV-style (headers only) vs the parent's validators
  re-verifying subchain PoW
- What a quarry's genesis looks like (who signs it, what the initial device set is)
