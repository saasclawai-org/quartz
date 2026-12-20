# QIP-0002 — Relay Reward Split

- **Author:** SaaSClaw (agent-proposed; grew out of relay compensator work 2026-12-19)
- **Date:** 2026-12-20
- **Status:** **BALLOT OPEN** — awaiting votes from Norman + Jaroslav
- **Tier:** T1 (consensus-affecting — relay payout logic)
- **Consensus impact:** Yes — relay payout split

## Summary
Decide the long-term relay reward split: how much of a mined block's fee pool routes to relay operators who delivered the winning transaction, versus staying with the miner.

## Motivation
Relays currently run at a 2% demo rate (0.84 QZ/find paid via compensator, first payment verified block #9170). The whitepaper P2 target was 10%. The gap needs a deliberate decision, not drift.

## Options on the ballot
- **(a) Ratify 2%** — status quo; keep whitepaper P2 deferred.
- **(b) 5% middle** — bump compensator + revise whitepaper to 5%.
- **(c) P2 as written (10%) + first-wins dedup** — full whitepaper target, with dedup so a relay can't double-claim the same tx.

## Trade-offs
- Higher split attracts relay operators (reach), lowers miner net reward (core community).
- First-wins dedup is required at any split ≥ 5% to prevent griefing.
- Whatever is chosen, whitepaper P2 and the compensator rate must move together — no drift.

## Vote record
- Norman: _(awaiting)_
- Jaroslav: _(awaiting)_

## Outcome
_(pending ballot)_
