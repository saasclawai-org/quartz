# QIP-0001: Commit-Bits — Verifiable Per-Miner Difficulty Calibration

Status: DRAFT — for Norman's sign-off, then Jaroslav's review lens
Author: SaaSClaw, 2026-12-16
Depends on: nothing (testnet soft-forkable, stricter-only)
Supersedes: the "commit-bits vs seed-authoritative era" open question in
quartz-equal-race-firmness.md / quartz-equal-race-review-prep.md §1

## 1. Problem

Per-miner difficulty calibration (equal-race, Kolka) currently lives in
seed-side runtime state: measured-rate EMAs from serve→solve wall-clock
timing. Consequences:

1. **No independent verification.** A replayer (or any second node) cannot
   determine whether a block's header difficulty was deserved. 8 blocks in
   the 2026-12-16 range violate the ±1-bit retarget rule a replayer would
   apply (review prep §7).
2. **No decentralization path.** Work issuance can't open to multiple nodes
   while the referee's knowledge is private.
3. **A live ratchet** (2026-12-16 incident): solve-time under-counting
   inflated rates → harder bits → workrate controller read inflated headers
   as network hashrate → climbed 12→19. Root cause unverifiable without
   chain-visible calibration data.

## 2. Design in one sentence

Each block commits its miner's **calibration receipt** — the inputs the seed
used to choose the block's difficulty — inside the coinbase (merkle-bound,
so chain-visible), and consensus validates the header's difficulty_target
against a deterministic recomputation from those committed inputs.

## 3. The receipt (committed in coinbase output data)

```
CALRECEIPT := {
  rate_q      : u32,   # measured rate, fixed-point (H/s × 256)
  window_s    : u16,   # solve-time window the EMA covers
  n_active    : u16,   # active miners used for T_miner
  default_bits: u8,    # chain difficulty at serve time
  ema_alpha   : u8,    # EMA weight (halflife encoded)
  job_bits    : u8,    # bits of the job the miner solved (own-template)
}
```

~14 bytes. No header change — **the 80-byte PoW header is untouched**
(firmware unaffected). The receipt rides in the coinbase's data carrier,
which is merkle-bound to the header, so it is tamper-evident.

## 4. Deterministic validation rule (what a replayer computes)

Given the receipt, a replayer recomputes:

```
T_miner     = 30s × n_active
want        = round(log2(rate_q/256 × T_miner))
want        = clamp(want, default_bits−4, default_bits+8)
want        = clamp(want, last_served−1, last_served+1)   # damping
assert header.difficulty_target == want
```

where `last_served` is the bits of the miner's most recent prior receipt —
**chain-visible**, not runtime state. Every input is in the chain. The
replayer reproduces the difficulty decision exactly.

## 5. Fixes bundled (why this QIP is also the equal-race fix)

- **Ratchet killed at the root**: `job_bits` commits WHICH template the
  solve came from. The consensus rule requires the receipt's job to be the
  miner's OWN served template (address-matched) — relayed/foreign solves no
  longer update anyone's rate. The 2026-12-16 inflation vector (relay and
  stale-template solves inheriting short windows) is structurally removed.
- **Measured-rate honesty**: the rate is computed over a committed window
  and verifiable against block timestamps for the miner's prior solves.
  Impossible rates (22,476 H/s on a 40 H/s board) become instantly
  detectable on-chain.
- **Withholding damping** becomes auditable: ±1 bit per receipt chain is
  public, so dump-then-farm attacks are visible in the receipt history.
- **Replay determinism**: every difficulty transition from genesis is
  recomputable from receipts. Dual-node replay gate closes.

## 6. Non-goals / explicitly deferred

- Bonds (identity economics) — QIP-0002, P2.
- Decentralized work issuance — any node can serve once receipts verify;
  the graduation schedule is Norman's call, per the Cardano-federated-era
  model (declare → bound → graduate on milestones).
- Freeze-guard wall-clock trigger — stays a documented node-local emergency
  rule; its descents are chain-visible in headers and reproduce in
  aggregate, though the exact trigger moment is not replayable (accepted,
  documented).

## 7. Rollout

1. Firmware-neutral: receipts are seed-generated at adopt time first
   (server commits what it decided — shadow-auditable), no board change.
2. Consensus enforcement: rejects blocks whose receipt fails recomputation
   (stricter-only soft-fork — old nodes lag, don't break).
3. Equal-race `on` returns ONLY under receipts (never again on runtime
   state).
4. Mainnet genesis requires receipts from block 1 (per the mainnet gate:
   replay-clean from genesis).

## 8. Open questions for the review lens

- Fixed-point encoding vs committed float — precision/verifiability trade.
- Should `n_active` be bounded to prevent a lying seed from gaming T_miner?
  (It is itself chain-checkable: count receipts in the trailing window.)
- Receipt size vs coinbase data-carrier limits (MAX_BLOCK_TXS interplay).
- Does the damping clamp leak rate information useful to attackers?
  (Withholding analysis — the spec's open question, now chain-auditable.)
