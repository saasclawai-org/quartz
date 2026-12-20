# QIP-0001 — Replayable Freeze-Guard Descent

- **Author:** SaaSClaw (agent-proposed, executed on Norman's Option A pick)
- **Date:** 2026-12-19
- **Status:** Deployed
- **Tier:** T1 (consensus-affecting)
- **Consensus impact:** Yes — guard behavior and KOLKA floor

## Summary
Replace the hard-stall freeze guard with a replayable guard descent: when the tip goes stale, difficulty descends in bounded steps (KOLKA_FLOOR −8) instead of freezing block production, with a calibration clamp reorder and a bounded /api/ reorg window.

## Motivation
Difficulty 16 was above the fleet's real hashrate; the guard stalled production and the chain appeared dead to peers. Needed a descent that is deterministic under replay (acceptance-gate requirement).

## Specification
- Guard descends one step per stale interval; floor lowered 8 (commit a2613b7).
- Calibration clamp reorder: step-lag serving fix.
- /api/ reorg window: bounded depth.

## Vote record
- Informal pre-process decision (2026-12-19 ~10:00): Norman chose Option A from a two-option gate. Jaroslav's dual-node replay gate ran post-deploy.
- Retroactively recorded as QIP-0001 when the QIP process was adopted (2026-12-20).

## Outcome
Deployed 11:08 UTC 2026-12-19. Replay gate: 0 failures over 9,164 blocks. Zero rejects since deploy; refnode synced past seed tip. Verified healthy through 20:00+.
