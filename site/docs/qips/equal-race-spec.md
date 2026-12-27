# Quartz Equal-Race Fairness — design spec
(aka per-miner difficulty calibration)
Status: PROPOSED — awaiting Norman's sign-off + Jaroslav's second lens. Not implemented.
Authored: 2026-12-15 by SaaSClaw, grounded in the live seed code (/srv/quartz-node/testnet.py).

## Problem
- Blocks are won by a hashrate-proportional lottery: a CPU/GPU implementation out-hashes boards 100-150× (≈6,540 H/s per CPU core vs 20-45 H/s per board) and takes a proportional share of blocks.
- The current backstop (30 accepted blocks/hour per payout address) bounds but doesn't equalize: the fast miner fills its quota then coasts; boards never hit the cap. Earnings: fast ~30/h, board ~2-4/h.
- Goal (Norman, 2026-12-15): a $5 board competes on equal terms with a datacenter — every miner wins equally often, whatever hardware it runs.

## Current machinery (what exists to build on)
- Served jobs carry `target_bits = chain.current_difficulty` — one network difficulty for everyone (single-source-of-truth, testnet.py:1962-1968).
- Submit validation already checks the solution against the JOB's target_bits (testnet.py:1489 `check_difficulty(vh, job['target_bits'])`) — per-job difficulty tracking exists ✓
- The work-rate controller (live 2026-12-12) tracks per-miner measured rates; the rate estimator exists (blockchain.py, 2026-12-11).
- Retarget: `retarget_difficulty_bits` per block, with freeze-guard/boot-clamp guards; adjustments logged (ADJ_EVENTS: retarget | freeze-guard | boot-clamp | boot-restore | shadow).
- Network hashrate est = 2^difficulty / mean_block_gap (testnet.py:796).

## Mechanism
- At work-serving time, compute PER-MINER target bits from the miner's MEASURED solve rate:
  - measured_rate = estimated from serve→solution timing on tracked jobs (a miner solving a bits-b job in t seconds runs at ≈ 2^b / t H/s).
  - target solve interval per miner: T_miner = BLOCK_INTERVAL_TARGET_S × N_active_miners (each of N miners expects one win per N×30s → the aggregate rate holds 30s).
  - bits_miner = round(log2(measured_rate × T_miner)), clamped to [floor, ceiling].
- The served job carries the per-miner target_bits; submit validation unchanged (already per-job ✓).
- The retarget's role shifts: instead of setting ONE network difficulty, it scales the calibration so the AGGREGATE block rate holds 30s (blocks landing fast → scale all miners' T up; slow → down).

## What changes / what doesn't
- Work serving: per-miner target_bits (was: one network difficulty for everyone).
- Submit validation: unchanged ✓ (already per-job).
- Block header: difficulty_target varies per block (per-miner) — the explorer/API already display per-block difficulty ✓.
- The 30/hour cap: stays as the anti-Sybil backstop.
- P2P peers: on the seed-authoritative testnet, the seed is the work issuer and the referee ✓; a decentralized-era design must let peers verify per-miner calibration (open question).

## Edge cases & attacks
- New miner: no history → start at the aggregate default bits; converge within 2-3 solved jobs.
- Lying about hashrate (reporting low): reporting is advisory; the seed measures actual serve→solution timing ✓.
- Solution withholding (find-and-hold solutions to look slower, then dump when difficulty drops): damp per-job bits changes (±1 bit max per adjustment); the 30/hour cap bounds the payoff.
- Miner churn: calibration state keyed by payout address; rejoin resumes.
- Sybil: N identities × equal odds = N shares — needs identity economics (signup cost) eventually; the cap backstops meanwhile.

## Rollout
- Stage 1 (shadow): compute would-be per-miner bits, log alongside the fixed difficulty — no behavior change (the ADJ_EVENTS shadow pattern exists).
- Stage 2: enable for gateway-attached miners (the Pi roster) — watch.
- Stage 3: fleet-wide; the cap stays as backstop.
- Jaroslav's lens between stages.

## Open questions (for the second lens)
- Withholding damping parameters.
- Sybil economics (signup cost vs cap backstop).
- Decentralized-era peer validation of per-miner calibration.
