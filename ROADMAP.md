# Quartz Roadmap

## ✅ Done
- [x] ESP32 mining firmware (M5Stack Core + LilyGO T3)
- [x] WiFi captive portal + mining protocol
- [x] On-chain messaging
- [x] SRAM PUF hardware binding in firmware (RTC NOINIT capture, fuzzy-commitment identity) — attestation computed but not sent or checked by nodes yet
- [x] WOTS+ quantum-resistant signatures
- [x] Autonomous device agent (rule engine + LLM endpoint)
- [x] Energy harvesting positioning (whitepaper + website)
- [x] Live hashrate tracking on node (`/api/v1/miners/active`)
- [x] **Real Ed25519** (orlp/ed25519 public domain impl + mbedtls SHA-512)
- [x] Headless firmware for LilyGO T3 (no display dependency)
- [x] PUF dev mode (warm boot re-enrollment, no cold boot needed for flashing)
- [x] Payment privacy v1 (reference node) — address streams, payment-channel bundles, watch-only audit export
- [x] OTS slot-reuse rejection + real WOTS+ verification in consensus tx validation
- [x] Payment streams + lanes in web wallet & Android app (ports cross-validated against the reference node)

## 🔨 In Progress
- [ ] Norman to flash Ed25519 build + erase flash for new wallets
- [ ] Norman to flash M5Stack display orientation picker (BTN C to cycle, BTN A to save)
- [ ] Norman needs WiFi setup on both devices after erase_flash

## 📋 Next Up — Build Order

### 0. Verification & Decentralization Track — ACTIVE (Dec 2026)

Phased response to the Dec 8-10 external security audit (Jaroslav Štěpán — independent node + findings). Each phase ships with an external test:

- [x] **P0 — housekeeping — SHIPPED 2026-12-10**: nBits alignment done — `bits_to_target`/`target_to_bits`/`check_difficulty` now implement consensus leading-zero-bits semantics (target = 2^(256−b), i.e. difficulty b = b leading zero bits); one shared encoding used by validate_block PoW, chain_work, the miner, and node.py's external-peer path — the Bitcoin-compact decode is removed, not worked around (audit finding #2 closed); test suite rewritten (29 passing); deployed with node restart, all 272k stored blocks verified against the new check; v089.17 firmware shipped (eFuse provisioning fix: fills all 32 KEY bytes, sets key purpose + write protection); classic v089.15 build shipped. *External test pending: before/after eFuse inspection on a re-provisioned board — including the CODING_SCHEME read (the P2 provisioning gate). Vehicle identified 2026-12-12: Qq82 (the demo relay) flashes v089.17 (bins published to /downloads/) → the before/after eFuse inspection completes this test.*
- [x] **P0.5 — accounting integrity (added 2026-12-10, per Jaroslav's engineering review 01 — docs/audits/)**: code complete + shipped 2026-12-11; formal external test pending. ✅ **coinbase v3 + consensus enforcement SHIPPED 2026-12-11** — the coinbase commits the full block height in the first input's prev_hash slot (BIP34-style; the legacy form stored height & 0xFF → 98.4% of TXIDs were repeats, most-colliding TXID 368×), consensus rejects height-commit mismatches + duplicate outpoints on the tip path, history grandfathered; ✅ **v3 balance-credit fix SHIPPED 2026-12-11** — _update_balances, _output_lock_height and undo_block still keyed on the legacy all-zeros coinbase marker, which v3 fails at every height > 0 (nobody credited since v3 shipped; the mint path masked it on the old chain) → shared _is_coinbase_prev(), 101 fresh-chain coinbases repaired, live crediting verified (supply = 50 + 42×height, exact at every check); ✅ **difficulty single-source-of-truth SHIPPED 2026-12-11** — the header claims consensus.current_difficulty, the miner mines it, validation checks it (the mined-vs-claimed divergence drove the 01:24-01:53 PoW-reject loop); ✅ **off-chain mint dependency REMOVED 2026-12-11** (testnet relaunch — the fresh chain mints only via coinbase rewards; the pre-mainnet blocker is cleared); ✅ **reset-vs-migrate DECIDED + EXECUTED 2026-12-11 04:03** — Norman's call: fresh testnet from block 0 (Jaroslav's input no longer gates the decision; old chain archived at /srv/saasclaw/backups/quartz-testnet-archive-20261211). UTXO reconciliation: the 11.44M-vs-175K discrepancy belonged to the old chain and is moot post-reset — fresh-chain accounting verified by construction. *External test: independent replay comparing tip, UTXO digest and balances on a second node against the FRESH chain — Jaroslav's Pi Zero 2 W streaming prototype (36.5 MiB peak RSS, all 272K old blocks) already proves the replay path.*
- [x] **P1 — verification cutover — SHIPPED 2026-12-11 (all three stages)**: /mining/submit recomputes CrystalHash(header, nonce) in verification mode and checks the target; accepted blocks use the board's header; server-side mining retires; block rate = real fleet find-rate. **Stage 3 (THE ADOPTION FLIP) SHIPPED 2026-12-11 ~15:10** — P1_MODE=adopt: served templates are real merkle-bound blocks paying the finder; submitted (header, nonce) must content-match a served template (prev_hash + merkle + address — C3 timestamp drift + in-field nonce are board-owned fields); block reconstructed from the board's EXACT as-mined buffer through the full validate_block gauntlet (firmware-exact CrystalHash PoW incl. the as-mined-input hotfix, commit 6f92948, after the 13:30–15:10 adoption freeze — template-vs-buffer input mismatch rejected every valid share); consensus.accept_block; server mining OFF. First 12 min post-fix: 1667→1686 (~1 blk/30s ≈ honest fleet find-rate at difficulty 13). **Stage 2 (real rejections + difficulty floors 14→13) SHIPPED 2026-12-11** (commit ef28917). **Stage 1 (verify-only) SHIPPED 2026-12-11** — every submit is now checked (structural: board hashed the served header; PoW: verification-mode CrystalHash recompute), async by design (background verifier thread — the inline version cost ~1s GIL-heavy Python per share and stalled the API during submission bursts), live stats at /api/v1/mining/verify-stats. Early finding: verification-mode recompute does NOT reproduce hardware hashes (eFuse HMAC + AES scratchpad divergence) — that trust gap is exactly what P2's attestation layer closes. *(Jaroslav's review 01 §6 confirms the current path empirically: submit ignores the job, stale jobs from a shared tip drive the 0-2s burst intervals — 76% of the last 1,000.)* *External test: dual-node A/B (independent node vs public). Partially verified 2026-12-12: the Pi bridged the difficulty controller's spike/drop via snapshot fallback and validated independently (P1 val lines through both transitions) — formal A/B writeup pending.*
- [x] **Independent full-chain audit - SHIPPED 2026-12-18**: tools/chain-integrity.py + docs/chain-integrity-report-2026-12-18.json - 8,376 blocks re-verified with from-scratch implementations (crystal-hash firmware-exact, txid/sighash, merkle, ledger replay, real Ed25519): linkage/merkle/timestamps/commits clean, PoW reproduced 8,375/8,376 (the miss = genesis under legacy server mode), ledger replay matches stored state exactly. One correction owned: the audit's first-pass Ed25519 failures were a verifier base58 bug, not the chain (25/25 verify).
- [x] **Ed25519 enforcement at block validation - SHIPPED 2026-12-18 (commit 0d1a9a5)**: was shape-only; sigs now verify over the wire message from||to||amount_sats (matching intake) OR tx.sighash (the canonical fallback). The audit's finding #1 closed. Two-format coexistence is an open decision (wire-msg vs sighash).
- [x] **Kolka equal-race calibration ON - SHIPPED 2026-12-18 (commit e9bb9b5)**: per-miner served bits at /mining/work (measured landed-solve rates, EMA 300s; bounds default-4...+8; +/-1 ramp; the 30/h cap as the backstop); sync/replay paths accept claimed difficulty within the Kolka bounds so calibrated blocks cross-validate. Norman-approved Dec 15/16; shadow since Dec 16; ON since Dec 18. Live-verified: served bits scale with measured rates (115 H/s -> 13 ... 2,628 H/s -> 17).
- [x] **Keyed-miner unlock - SHIPPED 2026-12-18 (commit 8ac60e6)**: the adopt PoW matrix tries registered device keys (the submit-path stash + the miner_keys registry) - keyed miners' blocks were unlandable since the adopt flip; first keyed blocks ever: 8737, 8744; the faucet replenishment resumed (8747). A partial step toward P2 chunk 4 (the node-side keyed verification).
- [ ] **NEW blockers (2026-12-18 audit + the peer-equality experiment)**: relay mode + mining crash when combined (the autonomy failover blocker - the traceback in the Pi's journal 22:28-22:33); the live genesis diverges from the VD-3 pin (ts/diff - the premine policy is pinned); the two-format signature decision (wire-msg vs sighash).
- [ ] **P2 — quarry registration + attestation** — **readiness assessed 2026-12-12 (post-PUF-deep-dive)**: the foundations are all shipped — P0/P0.5/P1 ✓, per-device eFuse keys burned (v089.17 provisioning ✓), the tx layer solid (coinbase v3 + the name-registry pattern to extend ✓), Ed25519 signing on-firmware ✓, the classic line builds again (v089.15 chip guard ✓). Remaining, 4 chunks: (1) **v090 provisioning** — burn per-device key (KEY1) + pubkey hash (KEY0), replacing the single-key v089.17 scheme; (2) **the quarry registration tx type** — on-chain (owner pubkey, name, device fingerprints) — extends the name-registry tx pattern; (3) **device→quarry binding** + registry validation; (4) **attestation signatures verified in submit + consensus** (the boards sign, the nodes verify — closes the software-fallback PoW gap the P1 finding exposed). Dependency: the P1 sync-cadence fix first (the orphan-waste gap — effective fleet hashrate ~130-185 H/s vs ~260 reported) so P2 lands on honest throughput numbers. Rough shape: (1) is a focused firmware session; (2)+(3) are the tx-layer lift; (4) spans firmware + node. **Provisioning gate (2026-12-12, Norman's catch): the boards' eFuse CODING_SCHEME is factory-set and unreadable from the node — NONE fits 32-byte keys per block, 3/4 caps a block at 24 bytes, REPEAT at 16. The v090 burn must read the scheme first (esptool read_efuse) and branch the key layout per scheme — a single-block 32-byte burn fails outright on 3/4/REPEAT. The same read is part of P0's pending eFuse inspection.** *External test: farm provisioned → first multi-device quarry.*
- [ ] **P3 — P2P gossip**: peer exchange, block/tx relay, heaviest-chain rule; boards submit to any reachable node. *External test: first external node joins the peer set.*
- [ ] **P4 — quarry economics**: reward routing into quarry balances; withdrawal cap 15% of quarry balance per 1008-block window (height-based, deterministic — no local clocks in consensus). Open design questions under external review: per-quarry cap × permissionless creation (sharding), re-registration lock resets, balance-vs-supply accounting. *External test: farm withdrawal distributions.*
- [ ] Mesh work tip-tagging (chain/tip tag on ESP-NOW job relay)

### 1. SX1276 LoRa Driver (point-to-point)
- [ ] Get T3 silkscreen version (V1.6? V1.6.1?) for pin mapping
- [ ] SPI driver for SX1276 register interface
- [ ] Basic TX/RX: send block header, receive nonce back
- [ ] Test with 2 T3 devices
- **Goal:** Prove radio works, 2 devices talk over LoRa

### 2. BLE Wallet Service (GATT)
- [ ] Implement service: `PUBKEY` (read), `ADDRESS` (read)
- [ ] Implement `SIGN` (write/notify) — phone sends tx hash, ESP32 returns signature
- [ ] Implement `SETUP` (write) — WiFi config via BLE
- [ ] Implement `WIPE` (write) — factory reset with button hold
- [ ] BLE bonding + MITM protection
- **Goal:** Phone app can read balance and sign transactions offline

### 3. LoRa Mesh Protocol
- [ ] Packet format: block headers (80 bytes), work templates (~150 bytes), nonce submissions (~64 bytes)
- [ ] Mesh routing: 3+ T3s relay for each other
- [ ] Bridge node logic: WiFi ↔ LoRa header rebroadcast
- [ ] Light client sync: last 1000 headers in flash (80KB)
- **Goal:** Off-grid mining with no internet dependency

### 4. Gateway P2P (TCP gossip)
- [ ] Peer discovery + connection management
- [ ] Block/tx gossip protocol
- [ ] Chain sync (new node catches up)
- [ ] Conflict resolution (fork choice)
- **Goal:** Multiple gateway nodes, network survives single node failure

### 5. Production Hardening
- [ ] Real Ed25519 verified on hardware (sign + verify test vectors)
- [ ] Secure boot + flash encryption (on fresh ESP-WROOM-32 boards)
- [x] Difficulty retarget algorithm - the workrate controller (+/-1 bit, 600s damping) replaced fixed difficulty 2026-12-12; Kolka equal-race added 2026-12-18
- [ ] Checkpoints for deep reorg prevention
- [ ] Mobile app (Android, BLE + QR scanner)

### 6. Quarry Economics — controlled release of mined coins
- [ ] Coinbase maturity: enforce `COINBASE_MATURITY` in consensus (constant exists, the check is a stub), show pending vs spendable in wallet balance
- [ ] Full quarry system: on-chain registration, 15%/week drip, PUF device fingerprints (mainnet milestone — whitepaper §Quarry)
- **Goal:** mined supply releases gradually, no staking, payments stay liquid

### 7. Messaging Wishlist — design exploration (Dec 2026)

The message-layer design from the P1-cutover night (2026-12-12). Nothing here is committed build order — it's the design direction, revisited after the core gates (difficulty controller, dual-node replay) — **both gates have now passed: the work-rate difficulty controller shipped 2026-12-12 (the 2-up-2-down experiment verified the bounded behavior and found the true equilibrium at 12), and the dual-node replay bridged the transitions via snapshot fallback ✓.**

- [x] **Prerequisite — the message-lane fix — SHIPPED 2026-12-12 (commit 380031d)**: the adoption path now attaches pending messages to fleet-mined P1 templates — the attach lived only in the disabled seed-mining path, so carriers never confirmed post-adoption (found via the demo-payment scan 2026-12-12). Verified live: the demo anchor + receipts confirmed on-chain; pay-to-pin and the web demo run on it.
- [ ] **The framing spec — four modes, one byte:**
  - Mode 0 — plaintext: public telemetry and registries (the sensor story — cold-01 readings, name registry). The current feature.
  - Mode 1 — vaulted placeholders (ClaimCheck pattern): device→owner — structure public on-chain, sensitive values replaced with reversible tokens vaulted locally. ClaimCheck already runs on the Pi (arm64). The chain reader is the vault holder.
  - Mode 2 — ECDH-encrypted: party-to-party, content hidden from everyone but sender + recipient. OPEN DECISION: ECDH-with-Ed25519 (easy, not quantum-safe) vs ML-KEM (quantum-safe, heavier on ESP32) — the chain pitches quantum-safe; decide with Jaroslav before the spec freezes.
  - Mode 3 — hash-anchored: arbitrary-length content off-chain, only its 32-byte hash on-chain. Integrity + timestamp provable; the chain stays lean. Reserve the mode byte now.
- [ ] **The vault-distribution layer**: the vault rides with the message, encrypted to the reader's address key — self-contained delivery (structure for the world, values for the reader). Reader pubkey derivable from tx history (no key exchange).
- [ ] **Vault storage + distribution**: the vault lives on the scrubbing device (the Pi for board telemetry — ClaimCheck already runs there; the wallet for composed messages), encrypted with the vault passphrase; distribution = per-reader vault blobs + Shamir-split at fleet scale; compression inside the blob (telemetry 2-4×).
- [ ] **Chunking**: self-delivering per chunk (mode framing per chunk) — longer messages via multi-tx, economics-bounded.
- [ ] **TX_DATA_LIMIT raise**: coordinated activation if a carrier use case demands bigger messages — last resort; exhaust the anchor mode first.
- [ ] **Blob hosting on nodes (Swarm-adjacent, scope-disciplined)**: hash-anchored blobs hosted by gateways/seed, pay-to-store via QZ — steal Swarm's postage-stamp pricing (per byte × duration). SCOPE BOUNDARY: a node feature (bilateral hosting, no swarm-wide availability guarantees, no reserve/erasure-coding) — NOT a decentralized-storage network; that's Swarm/IPFS/Arweave territory and a multi-year lift. Nodes-as-storage utility = QZ use #4 (mining, payments, messages, storage).

**Conventions (free, do first):**
- [ ] No real names or identifiers in public payloads (the biggest leak — device labels like `Jarda-S3-01` are on-chain forever).

**Known constraints (honest):**
- 256-byte data field per tx (TX_DATA_LIMIT) — consensus constant; ~195-227 usable plaintext bytes encrypted (AEAD overhead).
- Metadata stays public regardless of encryption (addresses, timing, size) — content privacy ≠ anonymity; real anonymity = the payment-privacy work.
- Messages live in every node's copy forever — the cap is the guardrail for permanence math.

**Positioning:** message transport, not a messaging service — paid, permanent, encrypted device messaging; the wallet is the client. Don't pivot the pitch; let the messenger grow on the wallet.

### 8. Protocol Governance & QIPs — OPEN (added 2026-12-12)

Brute-force stays the mode for Tier 1/2; gates only where a change can fork the network. Full spec: docs/PROTOCOL-CHANGES.md · decision log: docs/DECISIONS.md.

- [ ] **QIP process — establish**: Quartz Improvement Proposals — numbered QIP docs (QIP-0001+), one page each (what / why / what breaks / firmware impact / migration plan). Required for Tier-3 (consensus) changes; Tier-1 (off-chain) and Tier-2 (node software, no consensus) ship same-day without a QIP. First QIP candidate: PUF attestation (P2). Second candidate (draft): parent chain + per-quarry subchains — docs/proposals/subchains.md, sequenced behind P2 + v090.
- [x] **Decision log — docs/DECISIONS.md (seeded 2026-12-12)**: one line per protocol decision (date · what · why · consequence). Seeded retroactively: dev-fund killed pre-git (rationale unknown — consequence: faucet dried, needed manual funding + the faucet miner), testnet reset 2026-12-11, today's changes (carriers, fee floor, hardening, largest-first, faucet miner).
- [x] **PROTOCOL-CHANGES.md — the three-tier spec (written 2026-12-12)**: Tier 1 off-chain (ship freely) / Tier 2 node-software (ship same-day, bundle to Pi) / Tier 3 consensus (proposal → shadow mode → dual-node replay → coordinated flip → rollback lane). Shadow mode already proven: the difficulty controller ran 1,671 shadow decisions before promotion (2026-12-12).
- [ ] **Beacon protocol-version**: nodes advertise their protocol version in /api/v1/nodes/register + the network graph — stale nodes become visible (the Pi ran 4+ patches behind, unnoticed until manually checked 2026-12-12).
- [ ] **Dual-node replay gate (Jaroslav)** — formalize as the standing acceptance gate for every Tier-3 change: the changed node re-processes chain history and must reach identical tip/UTXO/balances before the fleet upgrades.
- [ ] **Soft-fork design discipline**: prefer stricter-only changes (old nodes lag gracefully) over looser ones (everyone upgrades or splits). PUF attestation should ship soft-forkable — old nodes see quarries as valid-but-unattested metadata.
- [ ] **P3+ — quarry-based governance (speculation)**: registered, PUF-attested devices signaling protocol votes — one-device-one-vote, Sybil-resistant by hardware. Parked so the idea isn't lost.

## 📈 Scaling Ladder — If Quartz Catches On

**The invariant that outranks TPS:** a $3 board must always be able to watch
its own wallet directly. Every scaling decision gets tested against
*"can a Super Mini still confirm its own payment without a server?"*

The bottleneck is not the protocol — it is the node. Machine payments are
~300 bytes; a 1MB block at 30s ≈ 3,000 txs ≈ 100+ TPS, and machine-economy
UX tolerates seconds-level confirmation. The ladder, in order:

### 1. Decentralize + real ledger model (trust work IS scaling work)
- [ ] Postgres-backed address/tx index (retire the in-memory balances dict)
- [ ] Multiple independent nodes with real p2p authority
- [ ] Compiled reference node (Rust/Go port) when Python becomes the ceiling
- **Goal:** no single process is the chain

### 2. Protocol dials
- [ ] Block size / cadence tuning (small txs make this cheap)
- [ ] Mempool admission + fee policy under load
- **Goal:** 100+ TPS without changing the device story

### 3. Physical aggregation (the structural rung)
- [ ] Gateway-batched swarms: N off-grid boards = one on-chain presence
- [ ] Batched sensor logs + pooled mining payouts
- [ ] Relayer Pool economics pay the batching layer
- **Goal:** tx pressure grows slower than device count

### 4. Parent chain + per-quarry subchains (QIP draft — proposal)
- [ ] Each registered quarry runs its own chain anchored to the parent by device identity (PUF-attested fleet = the validator set)
- [ ] Proposal + sequencing: docs/proposals/subchains.md — behind P2 attestation + v090 orphan fix, gated on real demand
- **Goal:** throughput scales with quarries; per-quarry state quarantined

### 4. Light proofs for devices
- [ ] Merkle-ized address/tx proofs (SPV-for-Quartz)
- [ ] Headers-only device sync (last-N headers in flash — pairs with the light-client item in the build order)
- **Goal:** a Super Mini VERIFIES its payment instead of trusting a node's JSON

**Growth curve buys time:** adoption arrives as miners first (each adds
hashrate, not transactions). Tx pressure comes from the use-cases — exactly
the gateway-batchable kind.

## 🔐 Payment Privacy — Plain English

**The rule: the chain is a notary, not a vault.** Use it to prove,
timestamp, and trigger. Keep the secrets' bodies off it.

### What's public — on purpose
Every payment shows which-address-paid-which-address, how much, and when,
forever. That's the price of a $3 Super Mini checking its own money without
trusting anyone's server: what everyone can verify, everyone can see.
Addresses are pseudonyms — but pseudonyms leak the moment they're reused.
Reuse one twice and strangers start assembling your customer list, your
price sheet, and your volume chart.

### Move 1 — Never reuse an address (done)
Every payment lands on a brand-new address that has nothing in common with
any address you've used before. They all grow from one secret seed, so one
backup still recovers everything — but on the public chain your payments
look like strangers passing cash. The reference-node wallet now works this
way (`StreamWallet`): fresh address on demand, rotation built in.

### Move 2 — Payment lanes (address bundles)
A utility paying 500 devices. A dairy paying a carrier every week. At
enrollment — QR code, contract signing, device setup — the receiver hands
the payer a list of future addresses, say the next 100. The payer works
down the list in order. The list carries addresses only, no keys, so the
payer can pay but can never steal. The world sees 100 unrelated addresses;
the two parties see one relationship. Hand the same list to an accountant
or insurer and they can watch every payment — and sign nothing. That's the
whole view-key story: private to the world, transparent to whoever you
choose.

### Move 3 — Your own devices (shared-secret streams)
When both ends are yours — sensor and your wallet — one shared secret
derives the same address list on both ends. Great for your own hardware
and for data commitments. Never for receiving from strangers: anyone
holding the secret can spend from that stream. From strangers, accept
bundles only.

### What stays visible — deliberately
Amounts and timing stay public. Hiding amounts ("confidential transactions")
is heavy cryptography — the one thing most likely to break "$3 board watches
its own wallet directly" — so it stays out until the hardware says otherwise.

### Data on chain: anchor, don't store
The 256-byte tx data field is for hashes, tiny commitments, short messages.
A machine that must prove what happened without publishing it writes only a
hash while things are quiet and reveals the real readings only if there's a
dispute. Every stored byte is a byte every $3 board must sync past — and
once written, it is there forever, unmoderatable. Keep payloads small and
priced so abuse is uneconomical.

**Status:** reference node, web wallet, and Android app all speak the same
stream/lane derivation — addresses match byte-for-byte across Python, JS,
and Kotlin (cross-validation vectors in `wallet/streams-vectors.json`).
The web wallet now shows a rotating receive address (one QR per request)
and can create/watch lane bundles. Next: balance aggregation across stream
addresses, gateway APIs, firmware adoption.

## 🏗️ Architecture Summary

```
                    ┌─── BLE ──── Phone App
                    │              (wallet, config,
                    │               balance, send)
                    │
     WiFi ESP32s ──┼──→ Gateway ──→ Other Gateways
     (M5Stack)     │    (VPS)       (TCP gossip)
                    │
     LoRa Bridge ──┘
     (T3+WiFi+LoRa+SD)
          │
     LoRa Mesh
     (T3 leaf miners)
```

| Transport | Purpose | Range |
|-----------|---------|-------|
| BLE | Phone ↔ ESP32 wallet | 10m |
| WiFi | ESP32 ↔ Gateway (mining/sync) | 50m |
| LoRa | ESP32 ↔ ESP32 (off-grid mesh) | 2-15km |

### Node Types
| Type | Hardware | Storage | Connectivity |
|------|----------|---------|-------------|
| Gateway | VPS | Full chain (disk) | WiFi + TCP |
| Bridge | T3 + SD card | Full chain (SD) | WiFi + LoRa |
| Leaf | T3 | Headers only (80KB flash) | LoRa only |
| Wallet | M5Stack/T3 | Keys only (NVS) | WiFi or BLE |
