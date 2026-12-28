# 🔮 Quartz (QZ)

**The solar-minable cryptocurrency. Mine with a $5 ESP32 and a solar panel.**

[Website](https://quartzchain.net) · [Block Explorer](https://quartzchain.net/explorer/) · [Wallet](https://quartzchain.net/wallet/) · [Whitepaper](docs/WHITEPAPER.md) · [Mainnet readiness](MAINNET.md)

---

## What is Quartz?

Quartz is a decentralized cryptocurrency designed to be mined **exclusively** on ESP32 microcontrollers. No ASICs. No GPUs. No server farms. Every block is bound to the physical silicon that mined it, and every wallet is quantum-resistant.

### What makes Quartz different?

| | Bitcoin | Helium | Quartz |
|---|---|---|---|
| Mining hardware | ASIC ($3,000+) | Hotspot ($400) | ESP32 ($5) |
| Power consumption | 3,000W | 5W | 0.5W (solar-friendly) |
| GPU-farmable | No (ASIC) | N/A | **Design goal (hardware binding; not enforced yet)** |
| Mining requires display | No | No | **No** |
| Barrier to entry | High | Medium | **$5 + solar** |

## Key Features

- **SRAM PUF identity** — Each board derives a device key from its chip's SRAM power-on fingerprint (in the firmware today). The design has every block attested with it so mining cannot be moved off the hardware; the testnet does not send or check the attestation yet, so this is a design goal, not a current guarantee.
- **CrystalHash PoW** — Memory-hard algorithm using ESP32's AES accelerator; per-block hardware attestation by design, not enforced yet.
- **Solar-Minable** — 0.5W power draw means a $5 ESP32 + small solar panel mines 24/7. No grid power needed.
- **Software Wallet** — Web and mobile wallet handle spending. Seed shown on serial at first boot, type it into your wallet app. ESP32 is a miner, not a signer.
- **On-Chain Messaging** — Transactions carry an optional data field (up to 256 bytes). Send messages that are permanently recorded on the blockchain.
- **LoRa Mesh** — Miners gossip over LoRa (2-15km range). No internet, WiFi, or cellular needed. Works offline in rural areas.
- **Captive Portal WiFi** — First boot creates a WiFi hotspot. Connect your phone, enter your WiFi password, and the device auto-connects forever. No computer needed for setup.
- **Fair Launch** — No dev fund, no ICO, no VC. MIT licensed. 42M emission + 50 QZ genesis allocation to the faucet.

## Quantum Resistance

Quartz uses **WOTS+ (Winternitz One-Time Signature Plus)** with a Merkle tree for key aggregation:

- **Signature basis**: SHA-256 hash chains (no number theory assumptions)
- **Parameters**: Winternitz w=4, 67 chains, Merkle height 8
- **Security**: ~128 bits classical, ~64 bits quantum (post-Grover)
- **Capacity**: 256 one-time signatures per address
- **Signature size**: 2,404 bytes (WOTS+ sig + Merkle auth path)
- **Why it matters**: Shor's algorithm breaks RSA, ECC, and Ed25519. WOTS+ only requires hash preimage resistance — no known quantum algorithm breaks it efficiently.

## Hardware-Bound Mining (PUF)

Each ESP32 has a unique silicon fingerprint — the power-on state of its SRAM cells. The firmware uses it to give each board a device key that is bound to the chip:

1. **Enrollment** (once, cold boot): a random 128-bit key is bound to the SRAM fingerprint with a fuzzy commitment; only helper data and a key hash are stored
2. **Reconstruction** (every boot): the key is rebuilt from the fresh SRAM sample plus the helper data; a failed rebuild never re-enrolls (fail closed)
3. **Attestation**: when the board finds a block it computes `SHA256(header || puf_key || nonce || salt)` for that block

**Status (December 2026):** the attestation is computed in the firmware but is not sent with the block, and no node checks it — so blocks are accepted and paid without any hardware proof. The design intent is that requiring it network-wide would keep GPU farms from out-mining real devices, because a device key would have to come from physical silicon. Two things still have to be solved before that intent holds: how a node verifies the response without holding the key, and how a software-made key is told apart from a chip-bound one. On the testnet, registration and per-miner submit limits at the node are what restrict mining today.

## Security Economics

Quartz doesn't try to match Bitcoin's absolute attack cost — that would require matching its energy consumption. Instead, Quartz achieves **better security economics** through a different model: physical device scarcity instead of energy expenditure.

### Attack Cost vs Network Value

The right question isn't "how much does an attack cost in absolute terms?" but "how much does it cost relative to what you'd gain?"

| | Bitcoin (2009) | Bitcoin (2026) | Quartz (500K miners) |
|---|---|---|---|
| 51% attack cost | ~$5K (GPUs) | ~$7B (ASICs + power) | ~$3.75M (250K ESP32s) |
| Network value | ~$0 | ~$1.2T | ~$100M (projected) |
| Attack cost / value | ∞ | ~0.6% | ~3.75% |
| Centralization risk | Low | **High** (10 pools control >50%) | **Designed** (hardware binding; not enforced yet) |
| Attack lead time | Hours | **Minutes** (hashpower rental) | **Registration-dependent** (design goal: months) |

Quartz at 500K devices has a **6x better attack-cost-to-value ratio than Bitcoin has today**. An attacker must spend 3.75% of the network's total value to attack it, vs Bitcoin's 0.6%. And unlike Bitcoin — where hashpower can be rented in minutes via mining pools — a Quartz attack requires physically acquiring, powering, and enrolling hundreds of thousands of devices over months.

### Why This Scales

Bitcoin wasn't born with $7B security. In 2009, a few thousand dollars in GPUs could have 51%-attacked it. Security grew with adoption — more miners, higher value, higher attack cost. Quartz follows the same flywheel:

```
More devices → higher attack cost → more valuable network
     ↑                                         ↓
     └───── more incentive to mine honestly ←──┘
```

The difference is Quartz's flywheel runs on **physical hardware** instead of **energy**. Each new miner increases attack cost by $15 and adds 0.5W of power — vs Bitcoin's $3,000 ASIC and 3,000W.

### What Quartz Can Honestly Claim

- ✅ **Quantum-safe wallets** — WOTS+ resists Shor's algorithm. Bitcoin's ECDSA does not.
- ✅ **Better attack-cost ratio at scale** — 3.75% vs Bitcoin's 0.6% at 500K devices.
- 🧪 **Designed to resist centralization** — hardware binding is meant to stop any pool from aggregating mining power it doesn't physically control. Not enforced on the testnet yet. Bitcoin's hashrate is concentrated in ~10 pools.
- ✅ **6,000x less energy** — 0.5W per device vs 3,000W per ASIC.
- ✅ **Slower attack surface** — months of physical provisioning vs minutes of hashpower rental.
- ❌ **Not nation-state resistant** — $3.75M is within reach of a well-funded attacker. Bitcoin's $7B is not.
- ❌ **Not battle-tested** — Bitcoin has survived 15+ years of continuous attacks. Quartz hasn't.

### Comparison

| Security property | Bitcoin | Quartz |
|---|---|---|
| Wallet quantum resistance | ❌ (ECDSA) | ✅ (WOTS+) |
| Mining centralization resistance | ❌ (ASIC pools) | 🧪 Designed (not enforced yet) |
| Attack cost / network value (at scale) | 0.6% | 3.75% |
| Attack lead time | Minutes | Months |
| Nation-state resistance | ✅ | ❌ |
| Energy per miner | 3,000W | 0.5W |
| Hardware cost per miner | $3,000+ | $15 |

## Tokenomics

| | Value |
|---|---|
| Total supply | 42,000,000 QZ |
| Dev fund | **0%** — killed, pure fair launch |
| Block reward (hardware-attested block — original schedule) | 50 QZ (Era 1) |
| Block reward (unattested block — original schedule, since removed) | 25 QZ (Era 1, phased out by Era 3) |
| Mesh relayer share | 10% of every block |
| Quantum security pool | 5% of every block |
| Miner share | 85% (attested) or 42.5% (unattested) — original schedule |
| Halving | Every 210,000 blocks (~8 years) |
| Attestation required | Not enforced on the testnet (design: every block) |
| Early adopter bonus | First 1,000 attested devices: 2x for 30 days — since removed (see whitepaper) |
| Founder timelock | 2-year CLTV, no override |
| Bug bounty | Community-funded |
| Premine | 0 |

### Reward Split per Block (Era 1)

```
Hardware-attested block (design, 50 QZ):
├── Miner:        42.5 QZ  (85%)
├── Mesh relayers:  5.0 QZ  (10%)
└── Quantum pool:    2.5 QZ  (5%)

Unattested block (design, 25 QZ):
├── Miner:        21.25 QZ (42.5% of 50)
├── Mesh relayers:  2.5 QZ  (5% of 50)
└── Quantum pool:    1.25 QZ (2.5% of 50)

Era 3+ (design): unattested blocks = 0 QZ
```

### Quantum Mining Eras

| Era | Blocks | Attested Reward (design) | Unattested Reward (design) | Years |
|-----|--------|-----------|----------------|-------|
| 1 | 0–210K | 50 QZ | 25 QZ | 0–8 |
| 2 | 210K–420K | 25 QZ | 12.5 QZ | 8–16 |
| 3 | 420K–630K | 12.5 QZ | **0 (banned)** | 16–24 |
| 4 | 630K–840K | 6.25 QZ | — | 24–32 |
| 5+ | ... | halves | — | ... |

Era 3 is the "quantum enforcement era" in this schedule — the point from which only hardware-attested blocks would earn rewards. Whether and when the network enforces attestation is still open; the whitepaper's emission section is authoritative for rewards.

## Supported Boards

Three tiers, one firmware. Compile-time flags (`QUARTZ_HAS_DISPLAY`, `QUARTZ_HAS_LORA`) select the right drivers.

| Board | Price | Display | LoRa | Role |
|---|---|---|---|---|
| **ESP32-WROOM** | ~$5 | ❌ | ❌ | Entry miner — cheapest crypto hardware on Earth |
| **Heltec WiFi LoRa 32 V3** | ~$15 | 0.96" OLED | SX1262 | Mesh miner — all three radios, solar-deployable |
| **M5Stack Core** | ~$35 | 3.2" TFT 320×240 | ❌ | Premium miner — dashboard display, same mining logic |

**One codebase, three sdkconfig presets:**

| Preset | Board | Display | LoRa |
|---|---|---|---|
| `sdkconfig.esp32wroom` | $5 ESP32 | None | None |
| `sdkconfig.heltec_lora32` | $15 Heltec | OLED 128×64 | SX1262 |
| `sdkconfig.m5stack_core` | $35 M5Stack | TFT 320×240 | None |

```bash
# Build for your board
idf.py -DSDKCONFIG=sdkconfig.heltec_lora32 build
```

## Quick Start

### Full Setup Guide

See **[setup guide](https://quartzchain.net/setup.html)** for the complete walkthrough.

### The Short Version

```
1. Flash firmware → ESP32
2. Plug in power (USB or solar)
3. Open serial terminal (115200 baud)
4. ESP32 shows 12-word seed phrase
5. Write down seed → type 'confirm'
6. ✅ Mining starts automatically
7. Open web wallet → enter seed to send/receive QZ
```

### Flash an ESP32

Browser flasher (Chrome/Edge): <https://quartzchain.net/download.html>

Single merged image (easiest — flashes at 0x0, no toolchain needed; pick your board, wallet/settings in NVS survive a re-flash — do NOT `erase_flash`):

- Classic ESP32 (WROOM/D0WD, e.g. DevKitC): [`quartz-esp32-merged.bin`](https://quartzchain.net/downloads/quartz-esp32-merged.bin)
- ESP32-S3: [`quartz-s3-merged.bin`](https://quartzchain.net/downloads/quartz-s3-merged.bin)

```bash
pip install esptool
python -m esptool --chip esp32 --port COM9 --baud 460800 write_flash 0x0 quartz-esp32-merged.bin
```

First boot opens a captive portal (`Quartz-XXXX` AP → http://192.168.4.1): enter WiFi + the **Node** your miner works through — your own Raspberry Pi node's LAN IP if you run one (see below), or leave the default. Changed networks later? Serial terminal → `wifi` command re-opens the portal.

Or the classic three-bin layout:
```bash
python -m esptool --chip esp32 --port COM6 --baud 460800 write_flash \
  0x1000 bootloader-v048.bin 0x10000 partition-table-v048.bin 0x20000 quartz-app-v048.bin
```

### Seed Phrase Security

The seed phrase is shown on **serial output** on first boot. Write it down on paper and type `confirm` to continue. The seed repeats on every boot until confirmed.

- **Primary**: Serial terminal (115200 baud) — plain text 12-word table
- **Secondary (WIP)**: QR code on serial, BLE provisioning, M5Stack display

The seed never goes over WiFi. The captive portal is for WiFi setup only.

### Run a Node

**Raspberry Pi / any Linux box (recommended, ~2 minutes):** a one-tarball
install — continuously p2p-synced chain, mining gateway for your ESP32s,
and autonomous block-building if the rest of the network is unreachable.

```bash
curl -LO https://quartzchain.net/downloads/quartz-pi-node.tar.gz
tar xzf quartz-pi-node.tar.gz && cd quartz-pi-node && sudo bash install.sh
```

Full guide: [`reference-node/pi-bundle/README.md`](reference-node/pi-bundle/README.md)

**From source (dev):**
```bash
git clone https://github.com/saasclawai-org/quartz.git
cd quartz/reference-node
pip install -e .
python3 testnet.py
```

## Architecture

```
┌──────────────────────────────────┐
│          ESP32 MINER              │
│                                   │
│  ┌──────────┐  ┌───────────────┐ │
│  │CrystalHash│  │   SRAM PUF    │ │
│  │  Miner    │  │   Binding     │ │
│  └─────┬─────┘  └───────┬───────┘ │
│        │                │         │
│  ┌─────┴─────┐  ┌──────┴────────┐│
│  │ AES-256   │  │ WiFi Mining   ││
│  │Scratchpad │  │ Client (HTTP) ││
│  └───────────┘  └───────────────┘│
│                                   │
│  Seed on serial (first boot)     │
│  Mining rewards → derived address │
└───────────────┬───────────────────┘
                │
    ┌───────────┴───────────┐
    │   Quartz Node          │
    │   (block validation)   │
    └───────────┬───────────┘
                │
    ┌───────────┴───────────┐
    │  Web/Mobile Wallet     │
    │  (send/receive QZ)     │
    │  Seed → keys → signs   │
    └───────────────────────┘
```

## Project Structure

```
quartz/
├── docs/WHITEPAPER.md          # Protocol specification
├── firmware/                    # ESP32 firmware (C/ESP-IDF)
│   ├── main/
│   │   ├── main.c              # Entry point + mining loop
│   │   ├── quartz.c/h          # CrystalHash PoW + blockchain
│   │   ├── quartz_puf.c/h      # SRAM PUF + fuzzy extractor
│   │   ├── quartz_wots.c/h     # WOTS+ quantum signatures
│   │   ├── quartz_wallet.c/h   # Hardware wallet (keys, signing)
│   │   ├── quartz_crypto.c     # BIP39 mnemonic + Ed25519 stubs
│   │   ├── quartz_display.c/h  # ILI9341 TFT driver
│   │   ├── quartz_wifi.c/h     # WiFi portal + mining HTTP client
│   │   └── quartz_supply_chain.c # eFuse + birth certificates
│   └── CMakeLists.txt
├── reference-node/              # Python reference implementation
│   ├── quartz/
│   │   ├── blockchain.py       # Blocks, headers, transactions
│   │   ├── crystal_hash.py     # PoW reference
│   │   ├── crypto.py           # Ed25519, BIP39, addresses
│   │   ├── quantum_crypto.py   # WOTS+ verification (node-side)
│   │   └── node.py             # P2P networking
│   ├── testnet.py              # Testnet seed node + API
│   └── tests/                   # Unit tests
├── android/                     # Android wallet (Kotlin/Compose)
└── README.md                    # You are here
```

## Current Status (Aug 2026)

**Working on real hardware:**
- M5Stack Core (ESP32-D0WDQ6) mining on testnet
- First blocks mined and accepted by node
- WiFi captive portal for easy setup
- On-chain messaging (send/receive via transactions)
- Display: mining dashboard, wallet, mail, seed phrase
- PUF enrollment + per-block attestation (computed in firmware; not yet sent or checked)
- WOTS+ key generation + signing

**Confirmed metrics:**
- Hashrate: 28 H/s on M5Stack Core
- Power: ~1.2W (ESP32 + WiFi + display)
- Electricity cost: $0.007/day at $0.25/kWh
- Block time: ~120 seconds at current difficulty

## Testing

```bash
cd reference-node
python3 -m pytest -v
```

## License

MIT — see [LICENSE](LICENSE).

## Links

- Website: https://quartzchain.net
- Block Explorer: https://quartzchain.net/explorer/
- Wallet: https://quartzchain.net/wallet/
- Whitepaper: [docs/WHITEPAPER.md](docs/WHITEPAPER.md)

---

*Quartz: The answer to everything, mined by everyone.*
