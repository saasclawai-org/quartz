# Quartz sync-cadence / orphan-waste analysis — 2026-12-13

**Task:** P2 prerequisite, Norman-approved. Quantify template-staleness waste from live
data, design a minimal Tier-2 (node-only, no consensus/firmware change) fix, implement
on a scratch copy, DO NOT deploy.
**Author:** SaaSClaw subagent (session ef2dc10e). **Status:** patch ready for review —
nothing deployed, quartz-testnet.service untouched by this agent.

> **⚠️ Concurrent deployment during this task (not by this agent):** another session
> deployed an unrelated fix-set to `/srv/quartz-node/testnet.py` and restarted
> quartz-testnet at **11:03:10 UTC** (`coinbase_wins` chain-truth win counting,
> `/api/v1/mine` exact-match relay list, miner-tracking moved before the relay
> return; earlier restart 09:43 UTC). The patch below was **rebased onto that
> 11:03 base** (md5 cc1573c0…) and re-verified there. Those changes do not touch
> the work-handler build span or the submit-handler adopt span. Interaction note:
> `coinbase_wins` scans adopted blocks' coinbases, so relay-adopted wins are
> automatically chain-truth-attributed by it — this patch's miner_stats credit is
> the transport-view complement, not a double count.

---

## 0. TL;DR

- The dominant waste is **NOT** the feared "boards mine stale templates for 30s" —
  stranded finds are ≈0 in the data (15 events in 13h with delay >10s after a tip
  change). The dominant waste is **first-finder orphan races**: fleet find rate
  (~220 finds/h) vs tip lifetime (~22.1s) ⇒ ~1.35 finds per tip ⇒ **25.8% of verified
  finds are doomed** ("fork has less work", 746 of 2,890 in 13.1h).
- The second leak is a **live concurrency bug**: the adopt-path template scan iterates
  a dict while poll threads insert into it → `RuntimeError: dictionary changed size
  during iteration` → submit dies with a 500 → **~54 finds/13h lost outright** (the
  board even misreads the 500 as success: `json_error` bodies carry `error`, no
  `status` key, and the firmware treats "no status key" as accepted).
- The giant `unknown_job` / "unknown template" pre-reject flood (**~10.5k/day, 83%
  of all shares**) is **mostly mesh-relay duplicates**, not stale mining: every board
  find is ESP-NOW-broadcast to its mesh peers, and every peer relays it to the node
  under **its own wallet address** — the address-strict template match rejects all of
  them. Avg **8.4 submissions per find** (max 29 observed). Zero hashrate cost, but
  they pollute every counter and — critically — they are rejected even when the
  finder's own submit crashed.
- Patch (scratch copy only): snapshot iteration + byte-slice content match +
  **relay acceptance** (match on prev_hash+merkle, finder-address preferred; block
  still pays the finder via its coinbase) + deepcopy-before-mutate + one
  `_tpl_build_lock` spanning the template-build and adopt spans (kills the
  serve-stale-during-adopt race and adopt-vs-adopt mutation races) + 1h age-prune
  for the template registry + tip metadata (`tip_height` / `served_at` / `tip_age_s`)
  in poll responses as v090 groundwork. **No consensus, controller, or firmware
  semantics touched.**
- Tests: `py_compile` clean, module import clean, 4 behavioral smoke tests pass,
  reference-node suite **362 passed / 1 failed** — the 1 is the documented
  pre-existing `test_build_block_template` failure (fails identically against the
  untouched package).

---

## 1. Live data (analysis window: Dec 12 21:44 → Dec 13 ~10:50 UTC, 13.1h)

Note: quartz-testnet was restarted at **09:43 UTC today (not by this agent)** —
verify-stats counters reset mid-analysis; journal lines span the restart seamlessly.

### 1.1 Node counters (verify-stats at pull time, pre-restart window)

| counter | value | share of submits |
|---|---|---|
| shares (submits seen by verify lane) | 12,511 | 100% |
| unknown_job (job_id not in served registry) | 10,402 | 83.1% |
| header_mismatch (job known, header [0:76] differs) | 2,016 | 16.1% |
| structural_pass | 93 | 0.7% |
| pow_pass (firmware-exact CrystalHash verified) | 2,109 | 16.9% |
| pow_fail / verify_errors / queue_dropped | 0 / 0 / 0 | — |
| adoption_rejected (passed PoW, lost consensus check) | 731 | 5.8% |
| rejected (pre-rejects) | 10,356 | 82.8% |

### 1.2 Journal event counts (13.1h)

| event | count | rate |
|---|---|---|
| adoptions (P1 val lines) | 2,144 | 163/h, **mean gap 22.1s** |
| "P1 adoption rejected: fork has less work" | 746 | 57/h — **100% within 0–2s of the previous adoption** |
| "P1 adopt pre-reject: unknown template" | 10,496 | 799/h — **95% within 0–2s, 4.6% at 2–10s, 0.1% beyond** |
| RuntimeError crashes in submit handler | 54 | 4.1/h |

### 1.3 Cadences

- **Board poll cadence (nginx access log, per address):** 10 active pollers, mean
  interval **28.4–29.6s** each (min 0–1s, max 32–57s) — matches the firmware's 30s
  work-fetch loop (`main.c` mining task: `(now - last_work_fetch) > 30`, and
  `nonce = 0` restart on every fetch).
- **Template builds:** ~1.35/s fleet (boards 10/29s ≈ 0.34/s + faucet CPU miner
  polling at 1.0s). Every poll **rebuilds** the template (`build_block_template`
  embeds `timestamp=int(time.time())` + per-board coinbase ⇒ fresh header each
  second ⇒ fresh `_p1_templates` entry per (tip, board, second)).
- **Topology (from pre-reject bursts):** every find is broadcast via ESP-NOW
  (`quartz_mesh_share_found`) and each connected peer relays it with
  `job_id="mesh"` under the **relayer's** address. Jaroslav's 8 boards form one mesh
  (7 relays per find: 1,214–1,314 pre-rejects each over 13h); Norman's 2 boards
  (R84Ns, R8kfau) show 189–232 (≈1 relay per find — 2-board cluster). Avg **8.4
  submissions per distinct find header**, max 29.

### 1.4 Where the staleness window actually is

- **Stranded finds (find on a replaced tip, submitted >2s after the tip change):
  ≈ zero.** Only 15 pre-rejects in 13h sit 10–32s after the previous adoption. The
  2026-12-11/12 ops-note fear ("boards keep hashing stale work until their next
  poll") does not materialize at current difficulty: the 29s firmware window is
  shorter than a typical find time, so finds are roughly uniform over a tip's
  lifetime — but they land via the finder's own submit fast enough that the race
  resolves inside ~2s. The "zombie miner" class is effectively absent today.
- **What the 0–2s clustering really is:** (a) the mesh relay flood arrives
  ~0.1–2s after each find (tautologically ≈ the adoption moment — the winner's own
  adoption is what moved the tip), and (b) race losers: with ~1.35 finds per tip,
  every extra find on the same tip loses if its submit lands after the winner's
  adoption — which, given ~1–3s ESP32 HTTP latency spread, is the 0–2s window.

---

## 2. Waste quantification

- **Orphan races (real hashrate waste):** 746 finds × 4,096 hashes (bits 12) ≈
  3.06M hashes ≈ **65 H/s** of the ~250 H/s real find-throughput — **25.8% of all
  verified finds**. Adopted-only throughput = 163/220 ≈ 74% ⇒ effective ≈ **185 H/s**
  vs ~250–290 H/s real/reported — consistent with the 2026-12-12 ops note
  (effective 130–185 H/s, controller W≈183). This waste is **inherent** to PoW
  racing at find-rate × gap > 1 and is NOT fixable node-side without consensus
  change (merging same-tip siblings = reorg accounting, already tracked in
  Review-02). Faster submit→adopt processing (this patch) shaves the loser window
  marginally; the structural fix is a v090 item (share-merge / per-board job
  splits, already on the roadmap).
- **Crash-lost finds:** 54/13h ≈ 1.9% of finds — **directly reclaimable** by the
  snapshot fix; additionally, relay acceptance means a crashed finder's find can
  still land via its peers' relays (belt and braces).
- **Mesh-relay pre-rejects:** ~10.5k/day — no direct hashrate cost (duplicates),
  but they (a) inflate unknown_job to 83% and make verify-stats unreadable, (b)
  spam logs (~800 lines/h), (c) get rejected even when the finder's submit died in
  the RuntimeError — with relay acceptance they become either adoptions (crash
  rescue) or truthful "fork has less work" duplicate rejections.
- **Stranded/retarget-boundary waste:** ≤ ~38/h worst case (the 2–10s bucket is
  mostly relay lag, not stranded finds; 10–32s bucket ≈ 1/h). Retarget-boundary
  waste is currently dormant (bits 12→13 transition handled; steady-state hold).
- **Header_mismatch (2,016/13h):** job_id = `"tpl_" + header[:12 bytes]` — all
  templates on one tip share it, so `_served_jobs[job_id]` is overwritten by the
  latest same-tip build; older finds on the same tip classify as mismatch. Cannot
  widen job_id: the board's `job_id` buffer is 32 chars (`char job_id[32]`) —
  firmware-locked. Stats-only distortion; documented, not patched.

---

## 3. Design decision (candidate directions, evaluated)

| candidate | verdict |
|---|---|
| Serve freshest template immediately at tip change | **Already true structurally** — every poll rebuilds from the current tip. The only node-side stale-serve source was the unguarded adopt span (a poll landing inside an adoption could build from the pre-adopt tip, ~1–5% of polls). Fixed with the build lock. |
| Tip-generation/age field in poll responses | **Implemented as additive metadata** (`tip_height`, `served_at`, `tip_age_s`). Today's boards ignore unknown JSON keys (their parser is per-key `strstr`), so it's safe now and is exactly what v090 firmware needs to discard stale work instantly. (The actual discard behavior is firmware — out of scope today.) |
| Tighten/cheapen the poll path right after adoption | Covered by the `_tpl_build_lock` atomicity (adopt span is short: PoW ~ms + async-dirty save). Polls wait ≤ the adopt span (~10–70ms) — negligible at ~1 poll/s. |
| Pre-emptively rotate cached templates on retarget | Already per-poll; registry entries are only *retained* for matching stragglers. Added 1h age-prune to bound the registry semantically (find windows ≪ 1h). |
| (added) Fix the RuntimeError race + O(1)-ish match | **Implemented** — snapshot iteration + stored `hdr_bytes` byte-compare (was: serialize ~10k templates per submit). |
| (added) Relay acceptance (mesh relays adopt) | **Implemented** — converts the 10.5k/day flood into truthful outcomes and rescues crash-lost finds. Security analysis below. |
| Per-board job splits / share-merge, sibling adoption, stale-tip adoption | **Rejected** — consensus changes (Tier-3), explicitly out of scope. |

## 4. The patch

Scratch copy: `/home/nmoore/.openclaw/workspace/quartz/scratch-cadence-20261213/`
(`testnet.py` patched **against the 11:03 UTC deployed base**, `testnet.py.orig` =
that pristine base, `cadence-fix.patch` = 612-line unified diff, +343/−225 lines
incl. re-indentation under the new lock).
**Deployed file untouched. Nothing restarted by this agent.**

### Functions/spans touched (4 hunks)

1. **QuartzChain.__init__** — adds `self._tpl_build_lock = threading.Lock()`.
   Lock order documented: `_tpl_build_lock → _save_lock`, never reversed.
2. **`_p1_verify_share` stats init** — adds `relay_submits: 0`. The
   `/api/v1/mining/verify-stats` endpoint serializes the stats dict verbatim, so the
   new counter surfaces automatically.
3. **Work handler (`do_GET` → `/api/v1/mining/work`, templates/adopt branch)** —
   - build span (tip read → `build_block_template` → difficulty override → carrier
     attach → serialize → `_p1_templates`/`_served_jobs` insert → response capture)
     now runs under `_tpl_build_lock`; the **response write stays outside** the lock
     (TCP backpressure must never block adoptions);
   - template entry gains `hdr_bytes` (raw served 80 bytes) for byte-slice matching;
   - prune becomes age-aware (1h cutoff + the old 12,000-count backstop) for both
     registries;
   - response gains `tip_height`, `served_at`, `tip_age_s` (additive, v090
     groundwork; today's firmware ignores unknown keys).
4. **Submit handler (`do_POST` → `/api/v1/mining/submit`, adopt branch)** —
   - match runs on `list(_tpls.values())` **snapshot** (kills the RuntimeError);
     match compares stored `hdr_bytes` slices `[4:36]` (prev) + `[36:68]` (merkle)
     with **finder-address preferred**; falls back to the first (prev, merkle)
     content match = **relay acceptance** (mesh relays now adopt);
   - block reconstruction uses `copy.deepcopy(_tpl['block'])` (required now that
     finder + relays match the same entry concurrently; with a fallback to the
     legacy shared object if deepcopy ever fails);
   - the whole match → `accept_block` → poison-eviction → mirror → pending-drain →
     blocks_found-credit span runs under `_tpl_build_lock`; all HTTP writes
     (`json_error`/`json_response`) moved **outside** the lock; success response
     fields captured inside the lock;
   - `blocks_found` credited to the **template's paying address** (the finder) when
     the submitter is a relay; `last_submit`/`hashrate` still track the submitter;
   - relay submits counted in `relay_submits`.

### Security review (relay acceptance)

- The matched template's merkle binds the coinbase — the block **pays the finder**,
  never the submitter; relaying is altruistic, so there is nothing to steal.
- The full `validate_block` gauntlet (firmware-exact CrystalHash PoW, linkage,
  coinbase height commit, merkle, tx rules) is unchanged; a fabricated submission
  still requires real PoW over a served (prev, merkle).
- Replay of an already-adopted block → "fork has less work" (fork check unchanged).
- Poison-tx eviction semantics unchanged (tx-index reasons only; relay duplicates
  fail fork/PoW checks, not tx checks).
- (prev, merkle) is per-(tip, board-build) unique because the coinbase (⇒ merkle)
  is per-board; ambiguity between boards cannot arise.

### Deadlock/concurrency audit

- Lock order `_tpl_build_lock → _save_lock` (adopt span). No code path takes
  `_save_lock` then `_tpl_build_lock`. Poll path takes only `_tpl_build_lock`.
  Async save-writer takes only `_save_lock`. Freeze-guard keeps its own
  `_guard_lock`, outside the new span. Legacy `mine_block` path (templates/legacy
  mode) untouched and not under the new lock.
- Verify lane untouched (queue worker thread; no shared-lock involvement).

## 5. Test results

| check | result |
|---|---|
| `python3 -m py_compile testnet.py` (pre-rebase and rebased) | clean |
| module import (exec_module of the patched file, both bases) | clean; handler defs load |
| SMOKE1: `deepcopy(real Block)` independence (header + tx items) | pass (both bases) |
| SMOKE2: match semantics — finder / relay / unknown / C3 timestamp-drift+nonce-in-field | pass (drifted header still matches via byte-slices) |
| SMOKE3: concurrent inserts vs iteration — plain-dict iteration crashed **1/30** (reproduces the live bug); `list()` snapshot stable 200/200 | pass |
| SMOKE4: 1h age-prune drops only stale entries | pass |
| reference-node suite (`pytest tests/`) | **362 passed, 1 failed** — `test_build_block_template`, the documented pre-existing failure (identical against the untouched package; my patch does not touch the `quartz` package). Same result re-run after the rebase. |

## 6. Rollout plan (Tier-2 ⇒ same-day per PROTOCOL-CHANGES.md)

1. Review `cadence-fix.patch` (612 lines; reviewable in 4 hunks). Confirm the
   concurrent 11:03 deploy is final first — if more node changes land, re-run the
   rebase (mechanical: same 4 edits, all context regions independent).
2. Deploy: `cp` patched file over `/srv/quartz-node/testnet.py` **with a dated
   backup** (`testnet.py.bak-20261213-cadence`), `python3 -m py_compile`, then
   `sudo systemctl restart quartz-testnet`.
3. Mirror to the repo copy (`reference-node/testnet.py` — currently byte-identical
   to deployed; keep it synced) + commit.
4. Watch the first ~15 min (the known restart washout: in-memory registry wipe →
   stragglers pre-reject for ~10 min — expected, self-healing).
5. Verify: `relay_submits` climbing in verify-stats; `unknown_job`/pre-reject
   lines collapsing from ~800/h to near zero; RuntimeError count = 0; adoption
   rate unchanged-or-better; no new rejection reasons in journal.
6. Bundle to the Pi **afterwards** (Pi runs the same node code as a relay; it does
   not serve templates to the fleet, but keep the install image consistent —
   `pi-bundle/`/`pi-dist/` refresh + dated tarball like 2026-12-11).
7. v090 firmware follow-up (not today): boards read `tip_height`/`served_at` from
   poll responses and drop work instantly on tip change + widen the 32-char job_id
   buffer; then the stranded/retarget-boundary waste classes disappear for good.

## 7. Risks / notes

- **Two node restarts happened during this task (09:43 and 11:03 UTC, neither by
  this agent).** Counters reset twice; post-restart stats show the usual washout
  transient (80/95 shares unknown_job in the first minutes after 09:43). Anyone
  comparing before/after numbers should anchor on the 11:03 reset and the
  concurrent deploy's own changes.
- The 0–2s race window is shortened only marginally by faster processing; the
  structural ~26% orphan tax remains until a v090/consensus-tier change.
- Relay acceptance shifts log noise from `pre-reject` (with addr/hdr) to
  `fork has less work` (no addr/hdr) for duplicate relays — quieter overall, but
  per-find forensics lose the addr/hdr lines on duplicates; `relay_submits` +
  `adoption_rejected` counters compensate.
- `_tpl_build_lock` hold time ≈ PoW + mirror (~10–70ms typical; the 290MB chain
  save is async/dirty-flag since 2026-12-08). Polls wait at most one adopt span.
- deepcopy of a template Block costs ~µs–ms (coinbase + ≤10 txs); adopt frequency
  ~163/h — negligible.
- Fleet co-location note: the pre-reject per-address counts prove all 10 boards
  share one ESP-NOW mesh neighborhood (Jaroslav's 8 + Norman's 2) — worth
  confirming the physical setup matches that assumption.

## Appendix: key file references

- Node: `/srv/quartz-node/testnet.py` (deployed, md5 35c1bf8e…) — work handler,
  submit handler, verify lane, registries `_p1_templates` / `_served_jobs`.
- Engine: `/srv/quartz-node/quartz/consensus.py` — `build_block_template`
  (timestamp = now ⇒ per-poll fresh header), fork logic ("fork has less work").
- Firmware: `workspace/quartz/firmware/main/main.c` (mining task: 30s fetch,
  nonce=0 restart, mesh share/relay), `quartz_mesh.c` (single-slot RX queues,
  broadcast helpers), `quartz_wifi.c` (submit parses `status`; **absence of a
  status key = treated as accepted** — 500s look like wins to boards).
- Nginx access log: per-address poll cadence source; journal: event timelines.
