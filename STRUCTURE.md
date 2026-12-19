# STRUCTURE.md — Quartz project structure

The whole project: five components, one chain. Updated 2026-12-19 (post the 2026-12-18 evening arc — the audit, sig enforcement, Kolka, keyed unlock, seed deploy, Pi update).

Instructions for working on this repo live in `AGENTS.md`. Deep design: `WHITEPAPER.md`, `docs/`. Board: `saasclawai-org/quartz-coordination#1`.

## 1. The core — chain + nodes (`reference-node/`)

- `testnet.py` — the node entry: the HTTP API (mining, send, OTA, faucet, info), sync, portal, console
- `quartz/` package:
  - `blockchain.py` — blocks, txs, merkle, rewards (42 QZ, halving every 500k blocks, 42M cap)
  - `consensus.py` — validation, UTXO, mempool, the engine (Kolka bounds, sync tolerance)
  - `crystal_hash.py` — CrystalHash v2 (the hardware-bound PoW, the variant matrix)
  - `crypto.py` — Ed25519, addresses (base58)
  - `quantum_crypto.py` — WOTS+ quantum sigs + the one-time-slot tracking
  - `params.py` — the VD-3 pinned profiles (`verify_pinned()` refuses boot on drift)
  - `attestation.py` — device attestation
  - `wallet.py`, `sqlite_store.py`, `storage.py` — the wallets + the storage lanes
  - `p2p.py`, `node.py` — the peer protocol
  - `mesh_pool.py`, `entropy.py`, `supply_chain.py` — the message pool, entropy, supply tracking
- The chain: the UTXO model, 30s blocks (testnet), the workrate controller + Kolka equal-race calibration
- **Nodes**:
  - **Seed** — `quartz-testnet.service`, `/srv/quartz-node` (a deployed copy), :21100 — the authority: mining jobs, OTA, the relay acceptance, the faucet
  - **Refnode** — `quartz-refnode.service`, the workspace, :21101 — the standby verifier (Jaroslav's dual-node replay)
  - **Pi** — `quartz-node.service`, `/opt/quartz-node` — the home gateway
- The seed-box services: the faucet-miner, the relay compensator, the pin service, IPFS pin storage

## 2. The Pi node (`pi-bundle/` → the published tarball)

- `quartz-node` — the gateway: serves jobs to the LAN boards, relays submits to the seed, `/opt/quartz-node`
- `quartz-llm` — the pay-per-ask inference node: qwen2.5:1.5b @ 0.5 QZ, LFM2.5 @ 1.0 QZ, ollama backend
- `beacon.py` — the 2-min cron feeding the network graph
- The registries: `miner_keys.json` (the keyed miners) + `allowed_miners.json` (the allowlist) — both ship in the bundle
- Update flow: `tools/build-pi-bundle.sh` → publish to `downloads/` → `install.sh` on the Pi (chain data preserved)

## 3. The miners (`firmware-c3/` + `firmware/`)

- **ESP32-C3 firmware** (v089.x): CrystalHash v2 mining (the eFuse-HMAC hardware binding), work-poll/submit, WiFi provisioning (serial / portal / BLE), signed OTA (version floor + self-confirm), the console (meshscan, wallet commands), the BLE status channel (v089.24)
- **Classic ESP32 firmware** (`firmware/`) — the S3/other variants
- Fleet state: 5 boards live (~30 H/s each); m5stack-001 + heltec-002 joined 2026-12-18; one C3 offline (the TP-Link WiFi issue, parked)
- Distribution: the web flasher tools + the firmware bins in `site/downloads/`, and the seed's signed OTA for the live fleet

## 4. The mobile wallet (`android/`)

- The Gradle Android app (Kotlin)
- Roles: the wallet (balance/send via the node API) + the BLE board provisioning
- In flight: the live provisioning feedback, the SSID picker, the in-app recovery screen
- Status: the build verification pending (this box vs the dev machine)

## 5. The website (`site/` → quartzchain.net)

- The repo **is** the docroot — site changes go live on git push
- Pages: the whitepaper, architecture, agents, bridge, cold-chain, ble-test, the network graph (beacon-fed)
- Docs: `WHITEPAPER.md`, `L2.md`, `VALUE.md`
- `downloads/`: the web flasher tools (`flash_c3.py`, `flash_wroom.py`) + the firmware bins, `beacon.py`, the Pi bundle

## The wiring

Boards mine → submit (via the Pi relay or direct to the seed) → the seed accepts → the refnode verifies → the wallet reads/writes via the node API → the website onboards and distributes. Coordination: the private board (`quartz-coordination#1`) + `AGENTS.md` (the agent instructions).

## Known gaps (the open review items)

1. The two-format signature decision (wire-msg vs sighash)
2. The controller-aware difficulty replay
3. The genesis pin divergence (the live genesis vs the VD-3 pin)
4. The empty CHECKPOINTS (the enforcement no-op)
5. The relay+mining coupling crash (the autonomy failover blocker)
6. The mobile wallet build verification
