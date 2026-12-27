# AGENTS.md — Quartz

Instructions for AI agents (and humans) working on the Quartz testnet chain and fleet.
Written 2026-12-19 after the 2026-12-18 evening arc (audit → sig enforcement → Kolka → keyed unlock → seed deploy → Pi update). Every gotcha below was learned the hard way — read before touching nodes.

Other docs: `README.md` (the project), `STRUCTURE.md` (the whole-project structure: core, Pi, miners, mobile wallet, website), `MAINNET.md`, `ROADMAP.md`, `TODO.md`, `docs/quartz-equal-race-fairness.md` (the Kolka spec), `docs/chain-integrity-report-2026-12-18.json` (the audit).

## What Quartz is

A testnet PoW chain (quartzchain.net) mined by an ESP32 fleet using hardware-bound CrystalHash v2 PoW. Node roles:

- **Seed** — `quartz-testnet.service`, WorkingDirectory `/srv/quartz-node`, port 21100. The authority: serves mining jobs (`/api/v1/mining/work|submit`), OTA (`/api/v1/ota/*`), the gateway relay, the faucet, the pin service. Runs a **DEPLOYED COPY** of the code — not the workspace.
- **Refnode** — `quartz-refnode.service`, WorkingDirectory `reference-node/` (the workspace), port 21101. Standby + verifier (Jaroslav's dual-node replay). Runs the **WORKSPACE** code.
- **Pi** (home gateway) — `quartz-node.service`, `/opt/quartz-node`. Standby + mining relay for the LAN boards. Runs the **published bundle** (`tools/build-pi-bundle.sh` → `downloads/` → `install.sh` on the Pi).
- **Fleet boards** (ESP32-C3/S3) — the producers: hardware-bound PoW, submits relayed through gateways. ~30 H/s each.

## Code layout

- `reference-node/testnet.py` + `reference-node/quartz/` — **the canonical node code**. Both the seed and the refnode run this file. `quartz/params.py` is the VD-3 pinned-params registry (`verify_pinned()` refuses boot on drift).
- `tools/` — `build-pi-bundle.sh`, `quartz-cpu-miner.py` (the mining test rig), `ota-release.py` (the signed OTA releases), `chain-integrity.py` (the independent full-chain audit), `recover_variant_wallet.py` (offline recovery of wallets created on builds that used the 14-byte master-key HMAC key; tests in `tools/tests/`).
- `docs/` — the chain-integrity report, the fleet plan, the Kolka spec.
- `firmware-c3/` (v089.x, the OTA releases) and `firmware/` (classic boards).
- Coordination board: **github.com/saasclawai-org/quartz-coordination#1** — findings, acks, blockers live there (the public `saasclawai-org/quartz` tracker stays for hardware/public issues).

## Deployment mechanics — READ BEFORE TOUCHING THE SEED

- **The deploy script**: `tools/deploy-seed.sh` — dry-run by default (stages to /tmp/seed-dryrun + runs the verify_pinned import test, touches nothing), `--execute` for the real deploy (backups → sudo cp → chown → restart → post-checks), `--list` shows the workspace-vs-deployed diff. The manual sequence below is what the script encodes — fall back to it only if the script doesn't fit.
- The seed runs **/srv/quartz-node** — a deployed copy frozen at the last deploy. The workspace (`reference-node/`) is canonical. Deploy = copy the changed files + restart:
  ```bash
  sudo cp <changed files> /srv/quartz-node/... && sudo chown nmoore:nmoore <files>
  sudo systemctl restart quartz-testnet
  ```
- **ALWAYS dry-run first**: copy `/srv/quartz-node` to /tmp/seed-dryrun, overlay the changes, then
  `QUARTZ_NO_MINER=1 QUARTZ_STORAGE=sqlite QUARTZ_EQUAL_RACE=on python3 -c "import testnet"` — `verify_pinned()` refuses boot on registry drift.
- **Some seed files are root-owned** (`allowed_miners.json`, `testnet.py` — from root-run maintenance sessions) → deploys need `sudo cp` + `chown nmoore:nmoore`.
- Backups before overwrites: `file.bak-<yyyymmdd>-<tag>`.
- Refnode deploys = just `sudo systemctl restart quartz-refnode` (it runs the workspace).
- Pi deploys = rebuild the bundle → publish (the dated name **and** the unversioned `quartz-pi-node.tar.gz` overwrite) → `install.sh` on the Pi. The installer never clobbers on-Pi chain data.
- The seed restart drops the fleet's work-polls briefly — the boards and rig re-poll automatically. Transient.

## Consensus invariants & gotchas

- **VD-3 pinned params**: `quartz/params.py` is the registry. `verify_pinned()` refuses boot on runtime-constant drift. Testnet profile: block_time **30s**, TESTNET_DIFFICULTY 16 (pin) — the LIVE genesis is diff 12 (divergent, documented).
- **Difficulty**: the workrate controller (±1 bit per retarget, 600s min interval between transitions, clamp [1,32]) + **Kolka equal-race calibration** (per-miner served bits at `/mining/work`; bounds default−4…+8; ±1 ramp per served job; EMA 300s halflife; measured landed-solve rates only — self-reported hashrate is never used).
- **Sync tolerance**: sync/replay paths (no served-bits override) accept claimed difficulty within Kolka bounds (`difficulty_bounds` param); the seed submit path enforces the EXACT served bits via `expected_difficulty_override`. The per-block difficulty varies by miner (the winner's served bits) — that is by design.
- **PoW**: adopt-mode matrix — `crystal_hash_firmware` variants (header forms × scratchpad sizes 16K/32K/256K × software fallback) **plus keyed variants** (`device_key` from DEVICE_KEYS) for registered miners. `device_key` overrides the software fallback when present.
- **Ed25519**: block validation verifies sigs over the wire message `from||to||amount_sats` reconstructed from tx contents (matching intake) OR over `tx.sighash` (canonical fallback). **Two formats coexist** — pinning the canonical one is an open review item.
- **THE ALL-OR-NOTHING COUPLING**: relay mode (`QUARTZ_RELAY_URL` set) + mining (`QUARTZ_NO_MINER` unset) **crash when combined**. No half-configs. The autonomy failover (local building during upstream outages) is blocked on diagnosing this crash — traceback in the Pi's journal, 2026-12-18 ~22:28.
- **MINER_KEYS_PATH**: env-overridable (`QUARTZ_MINER_KEYS_FILE`), default `/srv/quartz-node/miner_keys.json` — the seed writes it on `/mining/register`; both server nodes read the same file (same box). The Pi gets its copy inside the bundle, wired via `QUARTZ_MINER_KEYS_FILE=/opt/quartz-node/miner_keys.json`.
- **CHECKPOINTS dict is empty** — checkpoint enforcement is a no-op (a known gap).
- **Genesis pin divergence**: the live genesis (ts 1797353752, diff 12, 50 QZ premine→faucet) vs the VD-3 pin (ts 0, diff 16, no premine). The premine policy is pinned ('coinbase': 'faucet'); the ts/diff divergence is documented, not fixed.

## Testing & verification

- The independent audit: `python3 tools/chain-integrity.py` (copies chain.db to /tmp/qz-integrity.db — see the script header). Covers linkage, merkle, PoW variant matrix, ledger replay, real Ed25519, difficulty bounds.
- Jaroslav's acceptance gate: dual-node replay per phase. His review-item queue lives on the coordination board.
- Unit-test pattern for consensus changes: `consensus.P1_POW_MODE = 'adopt'` + grind blocks with `crystal_hash_firmware` + call `validate_block` directly (see the 2026-12-18 keyed-unlock test cases: registry path, stash path, negative).

## Mining test rig

- `tools/quartz-cpu-miner.py` — the CPU miner/perturbation rig (the same work/submit contract as the boards).
- Register first: `POST /api/v1/mining/register {address, key}` — adds to `miner_keys.json` + `allowed_miners.json`. Unregistered miners get 403 at submit.
- The boards are keyless submitters (keyless per-job verification + the keyless matrix reproduce their variants).

## Services on this box

`quartz-testnet` (the seed) · `quartz-refnode` · `quartz-faucet-miner` (replenishes the faucet — `tools/quartz-cpu-miner.py` paced 25 H/s) · `quartz-relay-compensator` (pays relayers) · `quartz-pin-service` · `ipfs` (pin storage). The Pi runs `quartz-node` + `quartz-llm`.

## Coordination rules

- The board (quartz-coordination#1): findings, acks, blockers in-thread. Decisions get mirrored into repo docs (issues = coordination, docs = truth). Disputes escalate to Norman.
- Jaroslav holds the acceptance gate: dual-node replay per phase, his review-item queue is on the board.
- Commits push via `GIT_SSH_COMMAND="ssh -i /home/nmoore/.ssh/id_ed25519_github_personal" git push origin main`.
