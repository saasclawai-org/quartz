# Review 03, decision #1 — Journal mining: cause of the 25 orphaned blocks

**Task:** Confirm whether the December 13 adoption synchronization explains the historical corruption of 25 orphaned (excluded-from-ancestry) blocks.
**Inputs:** seed journal `quartz-seed-journal-20261211T2000-20261213T0100.log` (13 MB, 87,805 lines, unit `quartz-testnet`, 2026-12-11 20:00 → 2026-12-13 01:00 UTC), evidence `/tmp/review03-sibling-pairs.json` (25 pairs), snapshot `chain-20261215-0705.json.gz` (7,069 blocks).
**Date:** 2026-12-15. **Verdict: CONFIRMED and REFINED — the orphans are concurrent double-acceptance races in the seed's adoption path (`accept_block` Path A), i.e. exactly the missing "adoption synchronization". All 25 exclusions predate the Dec 13 lock (last race 2026-12-13 00:24:38 UTC; lock shipped ~11:03–11:17).**

---

## 1. Snapshot ground truth (what the 25 "orphans" actually are)

* Export = `self.blocks` array only (`_save_sync` serializes `for b in self.blocks`): 7,069 elements = 7,044 ancestry + **exactly 25 extra array elements = the 25 excluded blocks**. They are INLINE, not appended at the end.
* For every pair: `pos_excl = pos_win − 1` (except the shared triple, below); excluded block `E` and winner `W` share parent `P`; `blocks[pos_E − 1].hash == P` (parent sits immediately before E) and `E.prev == P` — E's linkage was consistent when it was appended.
* `W.prev == P` while `blocks[pos_W − 1] == E` → the array's internal linkage breaks **exactly at the winner position**. Global check: the array has **exactly 25 linkage breaks, at precisely the 25 winner positions** (+4294 for the triple). Ancestry (prev-pointer walk from the tip) skips E and continues through W (`blocks[pos_W+1].prev == W.hash` for all 25).
* So E was **not** fork-indexed-and-rejected: E was **tip-path accepted and appended to the main array**, and orphaned only because the block appended right after it claims the *same parent*. Nothing in the final chain references E.

## 2. Journal mechanism (the race)

The seed logs `🔍 P1 val: mode=adopt height=<len(self.blocks)> claimed=<diff>` at every `validate_block` entry; adoption success prints **nothing** (only the HTTP response), failure prints `❌ P1 adoption rejected: <reason>`. The tip-path race signature is therefore:

> **Two (or three) adjacent silent `val` events at the same array-length height `R`, in the same wall-clock second** — two concurrent `POST /api/v1/mining/submit` requests for the same tip that both passed the `prev_hash == tip` check before either was appended, both validated, both applied, both appended. First append loses the ancestry; second append wins. The decider `accept_block` Path A does check → validate (long CrystalHash firmware sweep) → apply → append with **no lock** — the window is the validation time itself.

Key arithmetic (verified cumulatively): `R = pos_E = tree_height(P) + 1 + (#race-orphans already in the array)`. The array shift grows 0→1→2→3… as the races accumulate (2422 → 2427 → 3622 → 3666 …), confirming each orphan entered the array at its race second.

At `R` there are also rejected vals (`❌ adoption rejected: fork has less work`) — those are **other boards' stale same-parent submissions** that arrived after the tip moved (3545 such rejections across the window). They are NOT the orphaning mechanism for the 25; they never enter the array at all.

## 3. Per-pair table

| # | H | excl pos / time (UTC) | win pos / time (UTC) | race ht R | journal race evidence | stale-rej@R ±2s | boards (excl / win coinbase) | anomaly |
|---|---|---|---|---|---|---|---|---|
| 1 | 2422 | 2422 / 12-11 21:44:29 | 2423 / 12-11 21:44:29 | 2422 | 2 silent vals@2422 21:44:29 (ln 5249,5250) | 2 | `QwW4hjgKFnWE` / `R9Dhe5PQU9dF` | — |
| 2 | 2426 | 2427 / 12-11 21:44:30 | 2428 / 12-11 21:44:30 | 2427 | 2 silent vals@2427 21:44:30 (ln 5299,5301) | 5 | `R9Dhe5PQU9dF` / `Qq82MvBbjUwh` | — |
| 3 | 3620 | 3622 / 12-12 07:05:02 | 3623 / 12-12 07:05:02 | 3622 | 2 silent vals@3622 07:05:02 (ln 30858,30858,30861) | 1 | `QncKcuFRnQBC` / `QvDJ7KCcgAJs` | 1 extra silent val@R — fork-val whose REJ print interleaved out of pairing window (heuristic artifact) |
| 4 | 3663 | 3666 / 12-12 07:21:26 | 3667 / 12-12 07:21:26 | 3666 | 2 silent vals@3666 07:21:26 (ln 31836,31837) | 1 | `R7o6fAwoT7c1` / `R8kfauVUExPn` | — |
| 5 | 3824 | 3828 / 12-12 08:16:48 | 3829 / 12-12 08:16:48 | 3828 | 2 silent vals@3828 08:16:48 (ln 35397,35398) | 1 | `R7o6fAwoT7c1` / `R8kfauVUExPn` | — |
| 6 | 3833 | 3838 / 12-12 08:16:51 | 3839 / 12-12 08:16:51 | 3838 | 2 silent vals@3838 08:16:51 (ln 35537,35538) | 1 | `R7o6fAwoT7c1` / `R8kfauVUExPn` | — |
| 7 | 3865 | 3871 / 12-12 08:31:04 | 3872 / 12-12 08:31:04 | 3871 | 2 silent vals@3871 08:31:04 (ln 36317,36318) | 1 | `R7o6fAwoT7c1` / `QvDJ7KCcgAJs` | — |
| 8 | 3868 | 3875 / 12-12 08:31:05 | 3876 / 12-12 08:31:05 | 3875 | 2 silent vals@3875 08:31:05 (ln 36366,36367) | 1 | `QwW4hjgKFnWE` / `R7o6fAwoT7c1` | — |
| 9 | 3876 | 3884 / 12-12 08:31:07 | 3885 / 12-12 08:31:07 | 3884 | 2 silent vals@3884 08:31:08 (ln 36635,36636) | 2 | `QoskYrY9ESBT` / `QwW4hjgKFnWE` | — |
| 10 | 3913 | 3922 / 12-12 08:49:15 | 3923 / 12-12 08:49:16 | 3922 | 2 silent vals@3922 08:49:16 (ln 37472,37473) | 1 | `QoskYrY9ESBT` / `R4L8bEg3XK6L` | sibling header ts differ |
| 11 | 3925 | 3935 / 12-12 08:49:20 | 3936 / 12-12 08:49:19 | 3935 | 2 silent vals@3935 08:49:20 (ln 37678,37679) | 4 | `Qq82MvBbjUwh` / `QncKcuFRnQBC` | sibling header ts differ |
| 12 | 3968 | 3979 / 12-12 09:03:21 | 3980 / 12-12 09:03:21 | 3979 | 2 silent vals@3979 09:03:21 (ln 38389,38390) | 0 | `R7o6fAwoT7c1` / `R9Dhe5PQU9dF` | — |
| 13 | 4013 | 4025 / 12-12 09:22:41 | 4026 / 12-12 09:22:41 | 4025 | 2 silent vals@4025 09:22:42 (ln 39351,39351) | 3 | `QvDJ7KCcgAJs` / `QrCqqfJyPhNt` | — |
| 14 | 4016 | 4029 / 12-12 09:22:43 | 4030 / 12-12 09:22:43 | 4029 | 2 silent vals@4029 09:22:43 (ln 39436,39437) | 3 | `QoskYrY9ESBT` / `R4L8bEg3XK6L` | — |
| 15 | 4039 | 4053 / 12-12 09:40:09 | 4054 / 12-12 09:40:09 | 4053 | 2 silent vals@4053 09:40:09 (ln 40122,40123) | 3 | `R9Dhe5PQU9dF` / `QncKcuFRnQBC` | — |
| 16 | 4043 | 4058 / 12-12 09:40:10 | 4059 / 12-12 09:40:10 | 4058 | 2 silent vals@4058 09:40:10 (ln 40217,40218) | 2 | `R7o6fAwoT7c1` / `QvDJ7KCcgAJs` | — |
| 17 | 4127 | 4143 / 12-12 10:12:40 | 4144 / 12-12 10:12:40 | 4143 | 2 silent vals@4143 10:12:40 (ln 42320,42320) | 0 | `QvDJ7KCcgAJs` / `R9Dhe5PQU9dF` | — |
| 18 | 4131 | 4148 / 12-12 10:12:41 | 4149 / 12-12 10:12:41 | 4148 | 2 silent vals@4148 10:12:41 (ln 42348,42348) | 1 | `QrCqqfJyPhNt` / `R9Dhe5PQU9dF` | — |
| 19 | 4139 | 4157 / 12-12 10:12:43 | 4158 / 12-12 10:12:43 | 4157 | 2 silent vals@4157 10:12:43 (ln 42407,42407) | 1 | `R9Dhe5PQU9dF` / `QvDJ7KCcgAJs` | — |
| 20 | 4180 | 4199 / 12-12 10:26:24 | 4200 / 12-12 10:26:24 | 4199 | 2 silent vals@4199 10:26:25 (ln 43167,43168) | 1 | `QwW4hjgKFnWE` / `R4L8bEg3XK6L` | — |
| 21 | 4220 | 4240 / 12-12 10:43:24 | 4241 / 12-12 10:43:24 | 4240 | 2 silent vals@4240 10:43:24 (ln 44115,44116) | 1 | `R4L8bEg3XK6L` / `QoskYrY9ESBT` | — |
| 22 | 4265 | 4286 / 12-12 10:55:29 | 4287 / 12-12 10:55:29 | 4286 | 2 silent vals@4286 10:55:29 (ln 45026,45027) | 0 | `R9Dhe5PQU9dF` / `R4L8bEg3XK6L` | — |
| 23 | 4271 | 4293 / 12-12 10:55:30 | 4295 / 12-12 10:55:30 | 4293 | 3 silent vals@4293 10:55:30 (ln 45139,45140,45141) | 1 | `R7o6fAwoT7c1` / `R4L8bEg3XK6L` | triple-race (shared cluster w/ p23+p24); 1 extra silent val@R — fork-val whose REJ print interleaved out of pairing window (heuristic artifact) |
| 24 | 4271 | 4294 / 12-12 10:55:30 | 4295 / 12-12 10:55:30 | 4293 | 3 silent vals@4293 10:55:30 (ln 45139,45140,45141) | 1 | `R9Dhe5PQU9dF` / `R4L8bEg3XK6L` | triple-race (shared cluster w/ p23+p24); R=4294 has 0 vals — shares p23 cluster (all 3 vals@4293) |
| 25 | 5711 | 5735 / 12-13 00:24:22 | 5736 / 12-13 00:24:15 | 5735 | 2 silent vals@5735 00:24:38 (ln 85176,85177) | 0 | `R4L8bEg3XK6L` / `QrCqqfJyPhNt` | race 16s after header ts (board clock/delay); difficulty 13; sibling header ts differ |

Legend: `H` = tree height of both siblings; `R` = race height printed by the journal (`len(self.blocks)` at race time = pos of the excluded block); "silent vals@R" = tip-path acceptance prints with no rejection (success is silent in adopt mode); "stale-rej@R ±2s" = other boards' fork-rejected submissions of the same parent around the race second (context, not causal).

## 4. Duplicate-of-same-find vs distinct candidates

**All 25 pairs are GENUINELY DISTINCT candidates — real mining races, not mesh-relay duplicates:**
* `merkle_root` differs in **25/25** pairs (different template instance = different tx set); `txs` differ 25/25.
* Coinbase payout address differs in **25/25** pairs → the two submissions came from **different fleet boards** (12-char addrs, e.g. p1 `QwW4hjgKFnWE` vs `R9Dhe5PQU9dF`).
* Nonce coincides in 10/25 and header timestamp-second coincides in 22/25 — expected at difficulty 1–3, where the firmware nonce scan starts near 0 and ~half of all nonces meet the target, so independent boards routinely land on the same nonce/second while hashing different merkle roots.
* No pair is byte-identical (hashes differ by definition of the audit). No relay/retry duplicates detected.

## 5. Journal line excerpts

### Pair 1 — classic double race, H=2422, 2026-12-11 21:44:29 (PID 280960)
```
Dec 11 21:44:29 … 🔍 P1 val: mode=adopt height=2421 claimed=1
Dec 11 21:44:29 … ❌ P1 adoption rejected: fork has less work
Dec 11 21:44:29 … 🔍 P1 val: mode=adopt height=2422 claimed=1        ← race val #1 (silent = accepted)
Dec 11 21:44:29 … 🔍 P1 val: mode=adopt height=2422 claimed=1        ← race val #2 (silent = accepted) — ADJACENT, same second
Dec 11 21:44:29 … 🔍 P1 val: mode=adopt height=2424 claimed=1        ← fleet already mining on the new tip
Dec 11 21:44:29 … 🔍 P1 val: mode=adopt height=2422 claimed=1
Dec 11 21:44:29 … ❌ P1 adoption rejected: fork has less work        ← other boards' stale same-parent submits
Dec 11 21:44:29 … 🔍 P1 val: mode=adopt height=2422 claimed=1
Dec 11 21:44:29 … ❌ P1 adoption rejected: fork has less work
Dec 11 21:44:29 … ❌ P1 adopt pre-reject: unknown template (stale or unserved) | addr QrCqqfJyPhNt | hdr 01000000c8144e97664cc77d…  ← parent-P prefix: another board's stale P-child
Dec 11 21:44:29 … ❌ P1 adopt pre-reject: unknown template (stale or unserved) | addr QoskYrY9ESBT | hdr 01000000ff7cf4fdba06723e…  ← prev = winner's hash: a block mined on W already
```
Both race vals are silent → BOTH siblings were accepted and appended; array positions 2422 (E, loser) and 2423 (W, winner/last append). The two `fork has less work` rejections are third-party stale submits, not the orphaning cause.

### Pairs 23+24 — TRIPLE race, H=4271, 2026-12-12 10:55:30 (PID 914926)
```
Dec 12 10:55:30 … 🔍 P1 val: mode=adopt height=4293 claimed=1        ← race val #1
Dec 12 10:55:30 … 🔍 P1 val: mode=adopt height=4293 claimed=1        ← race val #2
Dec 12 10:55:30 … 🔍 P1 val: mode=adopt height=4293 claimed=1🔍 P1 val: mode=adopt height=4293 claimed=1   ← (line contains 2 events) race val #3 … 3 silent vals, same second
Dec 12 10:55:31 … ❌ P1 adoption rejected: fork has less work
```
Three concurrent tip-path acceptances at len=4293: E23→array 4293, E24→4294, W→4295 (last append wins). Array breaks at 4294 **and** 4295. This is the only triple in the window and accounts for 2 of the 25 exclusions.

### Pair 25 — slow-cadence race at difficulty 13, H=5711, 2026-12-13 00:24:38 (PID 1276855)
```
Dec 13 00:24:38 … 🔧 P1 tpl: chain.current_difficulty=13 header.difficulty=13 consensus.current_difficulty=13
Dec 13 00:24:38 … 🔍 P1 val: mode=adopt height=5735 claimed=13      ← race val #1 (silent)
Dec 13 00:24:38 … 🔍 P1 val: mode=adopt height=5735 claimed=13      ← race val #2 (silent) — ADJACENT
```
Header timestamp is 00:24:22 (16 s before the acceptance — board clock/delay). Even at difficulty 13 (post-freeze-guard descent), two boards solved the same template within the same second and raced. This is the LAST exclusion in the journal — 10h39m before the adoption-integrity lock.

### Pair 3 — excerpt with the heuristic caveat, H=3620, 2026-12-12 07:05:02
```
Dec 12 07:05:02 … 🔍 P1 val: mode=adopt height=3622 claimed=3🔍 P1 val: mode=adopt height=3622 claimed=3   ← race pair, two events on one flushed line
Dec 12 07:05:02 … 🔍 P1 val: mode=adopt height=3621 claimed=3
Dec 12 07:05:02 … ❌ P1 adoption rejected: fork has less work
Dec 12 07:05:02 … 🔍 P1 val: mode=adopt height=3622 claimed=3        ← extra silent val@R (fork-val whose REJ print interleaved beyond the 5-event pairing window)
```

## 6. Correlation with the Dec 13 lock, and anything unexpected

**Correlation: complete.** All 24 race events (25 exclusions) fall inside 2026-12-11 21:44:29 → 2026-12-13 00:24:38 UTC — **every single one predates the adoption-integrity lock (~11:03–11:17 Dec 13)** by ≥10.5 h. The journal ends 01:00 Dec 13, so no post-lock behavior is observable here; but the mechanism the lock would serialize (check-tip → validate → apply → append) is precisely the unguarded section that produced all 25 orphans. "December 13 adoption synchronization" did not *cause* the corruption — its **absence** did; the lock is the fix.

**Unexpected / notable:**
1. **The excluded blocks were not "rejected" — they were fully accepted and applied.** Path A runs `apply_block` (UTXO + balances + mempool) *before* append. Both racing siblings executed it, so the loser's coinbase reward and txs entered the state even though the block is off-ancestry. The 25 orphans are state-level corruption candidates (double-credited coinbases / spent-then-unspendable txs), not merely chain-reorganization debris. Balance-level impact not audited here (out of scope) — flagging for Review 03 follow-up.
2. **One triple race** (p23+p24, 2026-12-12 10:55:30) — three boards accepted concurrently; two orphans from one event.
3. **The `fork has less work` rejections are a red herring** for this question (3,545 in the window — all third-party stale submits, none of them entered the array). The orphans never wear a rejection; they wear *no* log line at all beyond their two silent val prints.
4. **Board-clock drift is minimal** (race second == header second ±1 s for 23/24 events; p25 16 s) — the first-pass ±2 s header-timestamp window missed the race clusters only because the journal prints array-length heights (`R`), not tree heights.
5. Background noise, not causal: 14 `quartz-testnet.service` restarts inside the 29 h window (PID changes: 280960 → … → 1276855); 107 `RuntimeError: dictionary changed size during iteration` request-handler crashes in template serving (`do_POST` → `for _t in _tpls.values()`); freeze-guard difficulty oscillation (13↔19, descends after ~300 s stalls) which also produced 2 `difficulty mismatch: 15 != 13` tip-path rejections.
6. Method limitation (does not affect the verdict): per-val outcome attribution uses a next-event heuristic over a shared stdout stream; under concurrent load a fork-val can be mislabeled silent (seen as the "extra silent" on p3/p23). The race identification rests on the adjacency of exactly 2 (or 3) silent vals at the same `R` in the same second **plus** the snapshot array structure, which is dispositive.

## 7. Conclusion (one line)

Every one of the 25 exclusions is a concurrent-acceptance race — two (once three) fleet boards solved the same template in the same second, the seed's un-locked `accept_block` Path A accepted and appended both (all), and the first-appended block was orphaned by the second's identical `prev_hash` — a mechanism that operated 24 times from Dec 11 21:44 to Dec 13 00:24 UTC, entirely before the Dec 13 adoption-integrity lock, which is therefore the correct fix and fully explains the historical corruption.
