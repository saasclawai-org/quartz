# Quartz Pi Node — your own gateway on the Quartz network

A full Quartz node + mining gateway that runs on any Raspberry Pi (or any
Linux box, ARM or x86). Pure Python 3 — stdlib plus two small deps the
installer handles (PyNaCl for wallet signing, pycryptodome for PoW
verification), ~80 MB RAM, <1% CPU. A Pi Zero 2 W is enough; Pi 4/5 is
luxury.

## What's new in the 2026-12-11 build

- Node code is the post-P1 **verification node**: every accepted block is
  verified with firmware-exact CrystalHash PoW over the miner's as-mined
  input. The P1 adoption cutover (2026-12-11) retired server-side mining
  network-wide — blocks exist only because boards mined them.
- nBits-aligned difficulty encoding, coinbase v3 height-commit consensus
  (BIP34-style), fresh-chain accounting fixes (P0.5).
- Ships the **fresh chain snapshot** (~2 MB): genesis 2026-12-11. The old
  274k-block chain was reset and archived at 04:03 UTC.
- The node's own software miner is **disabled** (`QUARTZ_NO_MINER=1`): this
  node verifies, serves, and relays your LAN miners' work upstream. CPU
  mining is pointless against CrystalHash hardware.
- New required dep: **pycryptodome** — PoW verification is AES-256-CTR
  based, not stdlib. The installer handles it; without it the node serves
  its snapshot but cannot validate/apply incrementally synced blocks.

## What this is

Three roles in one systemd service:

1. **Standby node** — continuously synced copy of the whole chain. Serves
   API, balances, block data to anyone on your LAN (or the internet if you
   expose it). No simulated miner runs here (`QUARTZ_NO_MINER=1`) — only
   real hardware mines through it.
2. **Mining gateway** — your ESP32s mine against THIS node on your LAN.
   Submits are relay-first: while your peers are reachable, blocks are
   built at the strongest tip in the network; rewards pay your miner's
   wallet address directly **in the coinbase** — the balance is carried by
   the block itself and recognized by every node.
3. **Autonomous failover** — if the upstream network is unreachable, the
   node builds blocks LOCALLY on its own synced chain. Your miners keep
   mining through an outage; the mesh reconverges when connectivity
   returns (longest chain wins, the loser resyncs).

## Install (on the Pi)

```bash
curl -LO https://quartzchain.net/downloads/quartz-pi-node.tar.gz
tar xzf quartz-pi-node.tar.gz
cd quartz-pi-node
sudo bash install.sh
```

That's it. The installer:
- copies node + chain snapshot to `/opt/quartz-node`
- installs + starts the `quartz-node` systemd service (auto-restart, enabled on boot)
- opens port 21100/tcp in ufw if present
- always restarts the service on reinstall (picks up new code) and
  preserves your existing chain data

Verify: `curl http://localhost:21100/api/v1/info` → JSON with chain height.

## Optional: LLM node flavor (sell inference for QZ)

The bundle ships `llm_node.py` — the validated "village LLM" from spike 001.
A gateway Pi sells local-model completions for QZ with **no escrow, no trusted
third party**: the customer pays the node's Quartz address (an ordinary
on-chain transaction from any wallet), the node verifies the payment against
the chain's own API (single-use txids — replay-proof), then answers with the
completion plus an **Ed25519-signed receipt** anyone can verify offline.

Enable it at install time:

```bash
sudo INSTALL_LLM=ollama bash install.sh   # real inference: installs Ollama + pulls model
sudo INSTALL_LLM=mock    bash install.sh   # demo backend, zero deps, any Pi
sudo bash install.sh                      # interactive prompt (answer y)
sudo PRICE_QZ=0.25 LLM_MODEL=qwen2.5:1.5b INSTALL_LLM=ollama bash install.sh
```

What you get:

- `quartz-llm.service` on port **8788**, verified payments at 0.5 QZ/request
  (configurable), backend defaults to Ollama + `qwen2.5:1.5b` when available
- Endpoints: `GET /price` → `{pay_to, price}` · `POST /request {prompt}` →
  `{job_id}` · pay via any wallet · `POST /claim {job_id, txid}` →
  completion + receipt · `POST /verify {receipt}` — offline, by anyone
- The node's wallet (`/opt/quartz-node/llm-node-key.json`) is generated on
  first start; reinstalls never clobber it, earnings accumulate on-chain
- Customers on your LAN (or the internet if you expose :8788) can pay from
  the Quartz Android/web wallet — the receipt proves what they bought

It reads the chain through the local `quartz-node` service, so it works even
when the upstream network is down (autonomous failover mode).

## Continuous chain sync (p2p)

The service syncs continuously via `QUARTZ_PEERS` — **no cron, no seed
monopoly**. List any number of peers (comma-separated): the seed, your
friends' Quartz Pis, anything running this node software:

```
Environment=QUARTZ_PEERS=https://quartzchain.net,http://192.168.1.42:21100
```

Every peer is polled; the node syncs **incrementally** (batched blocks + a
tiny state payload — kilobytes, not the full snapshot) from whichever peer
is furthest ahead. Foreign blocks pass full consensus validation
(prev-hash linkage + PoW + UTXO rules) before being applied. The full
snapshot (~2 MB on the fresh chain) is only pulled when bootstrapping
(>200 blocks behind) or on deep divergence. If a peer is unreachable it is
skipped for that poll; if all
are, the node keeps serving its last good state.

Add YOUR node to other people's peer lists — any node can serve the chain
to any other. That's the mesh: N sources, no single point of failure.

Log signature of healthy p2p sync: `🔄 Synced +N blocks: X → Y` lines in
`journalctl -u quartz-node -f` every minute or so.

## Mine through your own node

Point your ESP32 at the Pi — **no firmware rebuild needed**:

1. Flash the latest firmware (single merged image, no toolchain needed):
   `https://quartzchain.net/downloads/` →
   `quartz-esp32-merged.bin` (classic ESP32) or `quartz-s3-merged.bin` (S3)
   → `esptool write_flash 0x0 <file>`. Wallet and settings in NVS survive
   a re-flash; do NOT `erase_flash` (that wipes the device's private key).
2. On first boot the miner opens a captive portal (`Quartz-XXXX` AP →
   http://192.168.4.1). Enter WiFi credentials **and the Node field**:
   `192.168.1.142` (your Pi's LAN IP; `host:port` also works — port 21100
   if you changed it). Re-check this field any time by re-opening the
   portal (serial command `wifi` resets provisioning).
3. The miner now works + submits through YOUR node. Check the box score:

```bash
# local: chain height + peers (miner stats live where blocks are built)
curl -s localhost:21100/api/v1/info | python3 -m json.tool
journalctl -u quartz-node -f          # 🔄 Synced lines, ⛏ local blocks on failover

# network view: hardware miner count, hashrate, recent blocks by miner id
curl -s https://quartzchain.net/api/v1/info
curl -s https://quartzchain.net/api/v1/blocks/since/40750

# the receipts: rewards pay the device wallet directly in the coinbase
curl -s https://quartzchain.net/api/v1/address/<DEVICE_ADDRESS>
```

While relaying (normal mode), `hardware_miners`/`total_hashrate` read ~0
locally — the stats live on whichever node built the block. That's
expected, not a bug.

Set `QUARTZ_LOCAL_MINE=1` to always build locally (fully seedless mesh).
If the upstream is unreachable, non-mining relays (faucet, sends) return
a clear 502; local chain serving always continues.

## WiFi provisioning recovery (firmware)

If a miner fails to connect after a bad SSID/password: serial terminal
(COM port, 115200 baud) → type `wifi` + Enter → it wipes provisioning and
re-opens the captive portal. Notes: ESP32 is 2.4 GHz only; portal fields
are case-sensitive. Never use `erase_flash` — NVS holds the wallet key.

## Making it public (optional)

Behind a home router the Pi is LAN-only by default. Options:
- **Cloudflare Tunnel** (recommended, no port-forward): `cloudflared tunnel`
  → exposes `quartz-pi.yourdomain` to the node port
- **Port-forward** 21100 (or reverse-proxy 443 → 21100 with nginx/caddy)
- **LAN-only** is fine too: miners/bridge on your LAN use it directly

## Upgrading from a pre-2026-12-11 bundle

The chain was RESET on 2026-12-11 (fresh chain from block 0; the old
274k-block chain is archived, not deleted). If your node still holds
pre-reset chain data — or chain data written by an older bundle's parser —
wipe it so the bundle snapshot bootstraps cleanly:

```bash
sudo systemctl stop quartz-node
sudo rm /opt/quartz-node/testnet-data/chain.json
sudo bash install.sh
```

The installer never clobbers `llm-node-key.json`, wallets, or any files it
doesn't ship. If you customized `testnet.py` or the `quartz/` package on
the Pi itself, back your changes up first — the installer replaces node
code with the bundle version.

## Future

This same box is the natural **mesh gateway**: USB-attach an ESP32 (or a
LoRa HAT) and it bridges radio traffic to the chain — the Helium-gateway
topology. The service runs as-is today; gateway duty is added later without
reinstalling.
