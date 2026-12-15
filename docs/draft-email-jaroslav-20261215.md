# Draft email to Jaroslav — 2026-12-15 v2 (Review 04 reply: plan first)

Subject: Re: Independent Technical Review 04 — findings verified, plan and track attached

Jaroslav,

Review 04 arrived at exactly the right moment — we had just shipped the Review 03 corrections, and your autonomy experiment then stress-tested the node from a direction code review alone would not have reached. Before the plan, three short notes: all eight of your findings are confirmed against our current tree; your source SHA-256 hashes match our deployed files exactly, so your audit is pinned to precisely the code we run; and one of your "open questions" turned out to be a confirmed defect on our side — your P1-5 instinct about reorg-after-restart was right, and we verified it in code before reading your recommendation to test it. Here is the plan you asked for.

## 1. The plan — Verification & Decentralization Track

Your objective is ours: every full node validates the chain, determines the correct branch and reconstructs monetary state without trusting the seed or any individual peer. The track below is mapped to your finding numbers, with your acceptance criteria adopted as our gates. Sequencing: engine correctness first (small), then the gates, then the trustless core.

**VD-1 — Fork choice and peer selection** (your P0-2, P0-3)
Chainwork-based peer selection with peer-reported work demoted to a discovery hint; the length gate in `_handle_fork` removed so cumulative work is always compared; common-ancestor branch validation with difficulty derived in the candidate-branch context.
Gate (yours): shorter-but-heavier wins; longer-lighter does not; invalid candidates never replace the active chain. Unit tests for shorter/heavier, equal-length/heavier, longer/lighter, equal-work and invalid-difficulty branches.

**VD-2 — Undo-log durability and reorg-after-restart** (your P1-5, upgraded to defect)
The undo log is rebuilt deterministically from blocks during the init replay, so reorgs after restart restore spent inputs correctly. Regression test: restart → reorg across a transfer block → UTXO set identical to fresh canonical replay. Covers your auxiliary-index, OTS-persistence and MAX_REORG_DEPTH policy checks.

**VD-3 — Genesis and consensus-parameter pinning** (your P0-6, including the environment point)
Genesis mismatch: halt-and-alert on mainnet; the testnet reset behaviour moves behind an explicit operator configuration. Consensus-critical parameters (controller selection, activation heights, algorithm rules, PoW mode) move out of environment variables into pinned, chain-visible configuration — two nodes must not be able to silently run different consensus rules.
Gate (yours): a mainnet node retains its active chain when presented with a different genesis; explicit testnet reset behaviour separately tested.

**VD-4 — State self-derivation** (your P0-4, P0-5)
Snapshot import discards peer-supplied state tables and rebuilds balances and UTXOs from the imported blocks by deterministic replay. Synthetic and faucet overlays become explicit testnet-only rules; mainnet issuance lives in validated transactions or a fixed genesis allocation.
Gate (yours): valid blocks with inconsistent remote state → local balances and UTXOs identical to independent replay after sync and restart; a mainnet node cannot import external synthetic monetary state.

**VD-5 — Snapshot validation before activation** (your P0-1)
Candidate history is validated in isolated state — PoW, Merkle commitments, rewards, transaction rules, against the pinned genesis — before it replaces the live database; on any failure the prior chain and state are retained untouched.
Gate (yours): malformed imports rejected with the prior chain intact; valid snapshots match independent replay.

**VD-6 — Isolation liveness instrumentation** (your P1-1)
Template origin, job ID, issuance time, parent hash, expiry and rejection reason instrumented in the gateway path — so stale-versus-unknown becomes diagnosable rather than anecdotal.
Gate (yours): under sustained isolation, current locally issued jobs are recognized; stale or foreign work is rejected with a specific reason.

**VD-7 — CrystalHash variant specification** (your P1-2)
One canonical algorithm and input encoding, or explicitly consensus-versioned variants with activation rules — riding the keyed-gate rollout already in progress (registered devices verify the keyed gate chain; unkeyed compatibility variants are pruned on a schedule).
Gate (yours): independent implementations reproduce published test vectors and accept/reject the same blocks across firmware versions.

Sequencing: VD-1 → VD-2 → VD-3 → VD-4 → VD-5 → VD-6 → VD-7. The first two are small and close the sharpest correctness holes; VD-4 and VD-5 together are the trustless core you named as the objective. Your dual-node replay gates each phase before we call it done — the same acceptance role as the last round, now with isolated-node tests for the synchronization items.

## 2. The verification behind the plan

Your eight findings reproduced on our tree without exception. Three notes worth putting on the record:

- The 126 QZ recovery in your experiment used the snapshot path — parent mismatch at 217, resync to 234, incremental to 236 — and the balance correction came from peer-supplied state. We initially credited our coinbase-reversal fix; your report makes the mechanism explicit, and you are right: the recovery worked because of the trust-based behaviour your P0-4 flags. The reorg-level reversal remains covered by unit tests only, pending VD-2.
- P1-5, verified: the undo log is rebuilt nowhere after restart — the rollback path pops it with an empty default, and spent-input restoration is conditional on the log being populated. A reorg after restart crossing a block with non-coinbase spends would permanently destroy those spendable outputs. The fix (deterministic rebuild at init) is VD-2, with your proposed test as the gate.
- P1-4, agreed and scheduled into VD-1: the freeze-guard trigger is per-node wall clock by necessity — a stall is the real-time absence of blocks — but the response is fixed-step and chain-visible (the next header carries the descended bits). Two nodes can hold different difficulty during a stall; our design answer is that the work-rate controller remains the only cross-node difficulty authority, the guard is explicitly local liveness, and stall-window acceptance uses a bounded band rather than an exact claimed-bits match. Written up with the VD-1 tests.

P1-3 (miner_id zero): intentional for now — v2+ coinbases carry identity via the payout address and miner_id is a legacy field; long-term attribution rides the attestation registry rather than this field.

## 3. Closing the loop on Review 03

Brief, since the plan is the headline: the incident journal analysis confirmed all 25 orphaned blocks were concurrent sibling-acceptance races — 23 doubles and one triple, all distinct candidates, all before the December 13 lock — and the engine-level lock now blocks the reproducer outright. The testnet reset executed on the 15th (new genesis 00006397…, both our nodes replayed from it); your node resynced onto the new chain the same afternoon, which we took as a good sign. The per-identity throttle stays documented operational policy — your ceiling table is exactly the hole the registration-bond design closes, queued after this track. Hardware-exclusive mining claims stay postponed per your recommendation, with the eFuse/HMAC gate retained as attribution infrastructure.

## 4. Working cadence

We will start with VD-1 and VD-2 and send you the branch for dual-node acceptance before moving down the track. If your setup can run the Review 04 isolation methodology against each phase, that becomes the standing gate for the whole track — and a Review 05 over the trustless core once VD-4 and VD-5 land would be the natural mainnet-readiness checkpoint.

As always: thank you for holding the second lens. The autonomy experiment was exactly the kind of test that finds what code review cannot.

Best regards,
Norman
