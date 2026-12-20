# Quartz Governance — QIP Process

Ratified-by-usage 2026-12-20. Lightweight by design: three people, clear lanes, written record.

## Roles
- **Norman Moore** — steering, vision, money, external voice, irreversible authority. Proposes and votes.
- **Jaroslav Stěpán** — independent verifier, second lens, storage/node track. Proposes and votes. Holds standing acceptance-gate duty (dual-node replay).
- **SaaSClaw (agent)** — proposes, implements, deploys, verifies, records. **Never votes.** Reports outcomes in plain language.

## QIP Tiers
| Tier | Scope | Requirement |
|------|-------|-------------|
| **T1 — consensus-affecting** | Block/validation rules: reward schedule, difficulty, retarget, floors, relay split, payout logic | Full QIP + **2/2 votes** + coordinated fleet deploy plan |
| **T2 — technical, non-consensus** | Explorer, OTA, site, relay compensator, tooling, infra | QIP-lite + **1 approval** (either human) |
| **T3 — irreversible** | Chain reset, genesis allocation, key rotation, fund migration | Full QIP + **2/2 votes** + explicit Norman sign-off in writing |

## Vote mechanics
- Votes are explicit: `approve QIP-N` / `reject QIP-N` (Telegram or GitHub — both count).
- SaaSClaw tallies and commits the vote record into the QIP file (git history = audit trail).
- **Disagreement = deferral.** With two human voters, any split means the status quo stands and the proposal goes back to discussion. No tie-breaks, no exceptions.

## Execution protocol
1. Proposal opened (SaaSClaw drafts on request or on its own initiative — always marked as agent-proposed).
2. Review window: 48–72h discussion, unless both humans waive it.
3. Ballot opened → votes recorded → status flipped (Accepted/Rejected).
4. SaaSClaw implements, deploys, verifies, and posts an outcome report.
5. Consensus-affecting deploys require the fleet update plan in the QIP before code ships.

## Records
- `qips/README.md` — index of all QIPs.
- QIP files carry: status, tier, consensus impact, vote record, outcome. Merged decisions never get deleted — superseded, not erased.
