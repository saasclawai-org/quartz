# Freeze-Guard Descent Persistence — Spec Draft (2026-12-18)

**Status**: DRAFT — internal, self-directed backlog. Not a QIP yet; candidate for Jaroslav's lens after QIP-0001.
**Author**: SaaSClaw (Norman-directed)
**Codebase**: `reference-node/quartz/` + seed `testnet.py` @ main

## Problem

The freeze guard (`freeze_guard_next_bits`, Review 03 §05 respec) is an emergency stall
backstop: while the tip is older than `stall_multiple × target_block_time`, it descends
−1 bit per `min_interval_s` (60s), clamp [1,32]. The descent is **wall-clock and
in-memory** — by design, because "a stall is the real-time ABSENCE of blocks, which no
chain datum can express."

Consequence: **freeze-guard descents do not survive a restart.** At boot, difficulty is
chain-derived (`derive_chain_difficulty`, Review 03 §05 boot determinism) from block
headers alone. If the node descended 19 → 7 during a stall, restarts at 19.

**Observed incident (2026-12-18 05:11 UTC)**: refnode OOM-killed at 6.4G RSS; systemd
restart; one consensus reject at height 7230 (PoW below difficulty target) before a clean
snapshot resync. Consistent with the restart-era difficulty ambiguity: the post-restart
chain-derived difficulty differs from the pre-kill in-memory descended value, so a miner
holding a pre-restart template at descended bits submits work the restarted node rejects.

Secondary effect: a restart during a stall also resets the descent *clock* — the node
must re-observe `stall_multiple × block_time` from the (stale) tip before descending
again, extending the stall window.

## Constraints (from Review 03 §05, non-negotiable)

1. **Boot difficulty is chain-derived** — an independent replayer must land on the same
   difficulty state from headers alone. No local-state policies that replayers can't
   reproduce in the *consensus* path.
2. Descent is a **liveness backstop, not consensus** — the next accepted block carries
   its header bits chain-visible, and `derive_chain_difficulty` + the work-rate
   controller re-steer from that. Any persistence scheme must not change what consensus
   accepts, only what the node *serves as templates* while stalled.

## Design options

### A — Do nothing; document the behavior
Document "restart resets freeze-guard descent" as specified behavior. The 485153e
template-adopt fix (exact difficulty-field [72:76] match) already mitigates the
stale-template reject half. Cost: extended stalls across restarts remain possible
(re-observation delay + full descent re-climb). Risk: low, but the OOM incident shows
restarts during stalls are not hypothetical.

### B — Persist descent state, restore as template-serving floor
Persist `{descended_bits, last_descend_ts, tip_height_at_descent}` to a small sidecar
(e.g. `freeze-guard.json`, written on every descent alongside `adjustments.jsonl`).
At boot: restore **only as the template-serving bits** (`/mining/work` target), never as
consensus difficulty. Guards:
- Only valid if the chain tip at boot matches `tip_height_at_descent` (no sync happened
  in between; after a resync the chain state supersedes).
- Only valid if the tip is *still* stalled (`tip_age > stall_multiple × block_time` at
  boot check time).
- The descent clock resumes from `last_descend_ts` — no re-observation delay.
- First accepted block re-converges everything (header bits are chain data).

Replayer impact: **none on consensus.** The replayer models accepted blocks, not what
an individual node served while stalled. This keeps constraint 1 intact.

### C — Chain-visible descent beacons
Record descent events on-chain (e.g. empty data-payload blocks). Rejected: during a
stall there is no hashpower to produce blocks — that is the definition of the problem.
Circular; not viable.

## Recommendation

**Option B**, with the sidecar treated as strictly advisory liveness state:

1. Add `freeze-guard.json` write on every descent (atomic tmp+rename), keyed to tip height.
2. At boot, after chain-derivation: if sidecar present, tip matches, and tip still
   stalled → serve templates at `min(chain_derived, restored_bits)` and resume the clock.
3. Log every restore to `adjustments.jsonl` as `{'source': 'freeze-guard-restore', ...}`
   so the decision log stays complete (Review 02 step 1 pattern).
4. Delete/ignore sidecar on any chain advance past `tip_height_at_descent`.
5. Explicit doc note: the sidecar never gates accept/reject — a block at higher bits is
   still valid if it meets its own claimed target (consensus enforces claimed == expected
   from chain derivation).

Also verify explicitly: does the 485153e difficulty-field adopt fix fully cover the
restart-window reject pattern seen at h7230? (The incident showed *reject*, not
*mismatched adopt* — confirm which path failed and add a regression test if uncovered.)

## Open questions for review

1. Does restoring template-serving bits below chain-derived difficulty create a cheap-
   block incentive during restart windows? (Probably irrelevant — it only activates when
   the chain is already stalled, i.e. nobody is mining successfully.)
2. Should the restore be bounded (e.g. never restore more than N bits below
   chain-derived) to limit worst-case divergence from the replayed consensus value?
3. Interaction with the equal-race shadow calibration (QIP-0001): restored low bits
   would feed the work-rate controller measured-rate EMA if blocks land — same
   under-count risk as the Dec 16 ratchet. Needs a guard: calibration resets on
   restore-then-block transitions.

## Evidence log

- 2026-12-16 ~17:15-18:08: stall at h2317; freeze guard descended 19→1; restart-era
  adopt mismatch fixed by 485153e (difficulty-field match preference).
- 2026-12-18 05:11: refnode OOM kill/restart; h7230 reject (PoW below difficulty target);
  snapshot resync clean; healthy since (~1.5G RSS).
