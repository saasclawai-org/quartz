# Protocol Changes — how Quartz ships them

Three tiers. The gate scales with what a change can break. Nothing else in
the process changes — ideas stay the engine.

## Tier 1 — off-chain
Services, demos, explorer, graph, tooling, docs. Anything that cannot fork
the network.
→ Ship same-day. No proposal, no gate.

## Tier 2 — node software, no consensus change
API surface, mempool policy, template building, selection policy, ops
fixes. The node ships new behavior but validation rules are unchanged —
old nodes accept new blocks.
→ Implement on the seed → test → bundle to the Pi → verify. Same-day.
No QIP required — note it in docs/DECISIONS.md.

## Tier 3 — consensus
Validation rules, reward schedule, difficulty mechanism, PoW, tx formats,
coinbase structure. Old nodes reject new blocks — a split network means
every block risks rejection.
→ Requires a QIP + all five gates below.

## The five gates (Tier 3)

1. **QIP** — one page: what, why, what breaks, firmware impact, migration
   plan. Numbered QIP-0001+.
2. **Shadow mode** — run the new rule in parallel, log what it would
   decide, touch nothing. Proven: the work-rate difficulty controller ran
   1,671 shadow decisions before promotion (2026-12-12).
3. **Dual-node replay** — the changed node re-processes chain history and
   must reach identical tip / UTXO set / balances. Standing gate:
   Jaroslav Štěpán.
4. **Coordinated flip** — one bundle: seed → Pi inside the same window;
   boards only if firmware changed (physical deployment is the slow tail).
5. **Rollback lane** — every change ships with a documented off-switch
   (env or flag).

## Soft-fork discipline
Prefer stricter-only changes: old nodes accept new blocks and lag
gracefully. Looser changes (new tx types, different validity) are hard
forks — everyone upgrades or the chain splits.
Design note: PUF attestation should ship soft-forkable — unattested
quarries read as valid metadata to old nodes.

## Emergency lane
Critical bugs ship immediately with no process. Documented in
DECISIONS.md after.

## Version visibility
Nodes advertise their protocol version in beacons — stale nodes are
visible on the graph instead of discovered during an incident.
