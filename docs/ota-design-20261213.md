# Quartz Fleet OTA — Signed-Manifest Firmware Updates

**Status:** implemented on branch `ota-signed-manifests` (2026-12-13) — P2 WiFi OTA.
ESP-NOW mesh OTA is explicitly OUT of scope (P3 mesh phase).
**Approvals:** design approved by Norman 2026-12-13 (morning session).

---

## 1. What this is

Every Quartz board (classic ESP32 WROOM + ESP32-C3, both 4 MB flash) keeps its
own firmware current by asking the node it already mines with:

```
GET /api/v1/ota/manifest          → signed release manifest (JSON)
GET /api/v1/ota/bins/<file>       → raw firmware image for one chip
```

Nodes serve **their own copies** of both files from `DATA_DIR/ota/` — LAN
farms keep working fully airgapped; there is no CDN dependency. (nginx
`/downloads/` is already no-cache; the API endpoints send `Cache-Control:
no-store` themselves.)

No existing endpoint changed. No consensus change. No mining-behavior change:
the OTA task runs **alongside** the mining loop (separate FreeRTOS task,
priority 2 below mining/WiFi at 5), never inside it. Mining only bumps a
counter; during the ~10 s flash-write phase hash rate dips briefly (SPI flash
mutex), then recovers.

## 2. Manifest format (wire form)

Canonical JSON — sorted keys, compact separators, UTF-8:

```json
{"bins":{"classic":{"file":"quartz-v08919-classic.bin","sha256":"<64 hex>","size":1514672},
         "c3":{"file":"quartz-v08918-c3.bin","sha256":"<64 hex>","size":N}},
 "ota_version":1,
 "released_at":"2026-12-13T17:30:00Z",
 "signature":"<128 hex chars>"}
```

**Signature:** Ed25519 over the canonical JSON of the manifest **without**
the `signature` field. Because `signature` sorts last, the wire form is the
canonical serialization of the full manifest, and a verifier reconstructs
the signed bytes with two string operations — strip the trailing
`,"signature":"<128 hex>"` and re-append the root `}` the comma replaced.
The firmware does exactly this (no JSON re-serialization); the node test
suite pins the reconstruction byte-for-byte against the release tool.

`ota_version` is a plain monotonic integer (start at 1, +1 per release).
It is independent of the firmware version strings (`v089.x`), which stay
human-facing.

## 3. Trust model

| Layer | Mechanism |
|---|---|
| Who may release | Ed25519 release key — public key **baked into every firmware build** (`main/ota_pubkey.h`, generated header). Private half `tools/ota-release-key.priv` (gitignored, chmod 600) |
| What is verified | Manifest signature first (bad signature ⇒ nothing is downloaded), then **sha256 of the bin verified incrementally while streaming** into the inactive slot; mismatch aborts before any reboot |
| Downgrades | NVS monotonic floor `qz_ota/floor` — manifests with `ota_version <= floor` are refused; the floor rises **only** after the new firmware self-confirms |
| Bad release in the wild | Bootloader rollback: `CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE` (verified present in this repo's IDF v5.3.1, `components/bootloader/Kconfig.projbuild` line 313) puts the new slot in `ESP_OTA_IMG_PENDING_VERIFY`; the app self-confirms only after **5 consecutive successful work polls** (~2.5 min of healthy mining); any reset before that ⇒ bootloader boots the previous slot. Note: IDF rollback triggers on the *next boot*, it is not time-based — a board that sits crashed-in-a-loop without rebooting stays pending until it reboots |
| Deliberately NOT used | `CONFIG_BOOTLOADER_APP_ANTI_ROLLBACK` — that locks versions into eFuses permanently; hostile to a fleet where a floor must occasionally be re-decided. The NVS floor is the fleet-friendly equivalent (and an attacker who can flash NVS can flash firmware anyway — the signature is the real gate) |
| Transport | Plain HTTP on the node the board already polls (relative paths from `quartz_wifi`'s host:port). TLS is not the integrity mechanism here — signature + sha256 are. Airgap-safe by construction |

## 4. Partition tables (BOTH chips, identical layout)

```
nvs,      data, nvs,     0x11000,  0x4000,
phy_init, data, phy,     0x15000,  0x1000,
otadata,  data, ota,     0x16000,  0x2000,
ota_0,    app,  ota_0,   0x20000,  0x1B0000,   ← 1.688 MiB
ota_1,    app,  ota_1,   0x1D0000,  0x1B0000,   ← 1.688 MiB
quartz,   data, nvs,     0x380000, 0x80000,    ← unchanged (512 KiB wallet NVS)
```

- The old single 3 MB `factory` slot is gone; the app now lives in
  `ota_0`/`ota_1` selected by `otadata`. Blank otadata (as shipped in the
  merged image's `ota_data_initial.bin`) ⇒ bootloader falls back to `ota_0`
  with an UNDEFINED (treated valid) state — exactly the pre-OTA boot path.
- Slot math: classic v089.19 app = 1.443 MiB (**14% headroom**), C3
  v089.18 app = 1.566 MiB (**7% headroom** — the C3 build carries BLE +
  mesh and is the binding constraint). Grow-room before this layout
  must be revisited: the C3 app has ~123 KB left; at the historical
  ~10 KB/month burn that is ~12 months of C3 releases. Watch
  `check_sizes` output per release; if a slot ever fills,
  `esp_ota_begin` fails cleanly (refuses, boots current slot) — no brick.
  Next widening means ANOTHER one-time USB flash — prefer trimming the
  C3 link (drop unused BLE profiles) before that day comes.
- `gen_esp32part.py` enforces `otadata` size = 0x2000 (two sectors); the
  32 KB gap at `0x18000` is deliberate reserved space so `ota_0` stays at
  the familiar `0x20000` flash offset.

## 5. Firmware behavior (`main/quartz_ota.c`, both chips)

1. `app_main` calls `quartz_ota_start()` right after NVS init — creates the
   `qz_ota` task (8 KB stack, prio 2).
2. Self-confirm pass: if the running partition is `ESP_OTA_IMG_PENDING_VERIFY`,
   count consecutive successful work polls (`quartz_ota_note_work_poll` /
   `quartz_ota_note_poll_failed` hooks in `quartz_wifi.c`); at 5 consecutive
   ⇒ `esp_ota_mark_app_valid_cancel_rollback()` + raise NVS floor to the
   staged `pend_ver`. A single failed poll resets the streak.
3. Boot check: wait for WiFi (≤ 120 s) ⇒ check the manifest once.
4. Steady state: check on **every 20th successful work poll** (~28 s each ⇒
   ~9-10 min). A node that can't serve work can't serve firmware either —
   no retry storm.
5. Update available (`ota_version > floor`): download manifest, verify
   signature, verify floor, stream bin → inactive slot (4 KB chunks, sha256
   on the fly, `esp_ota_begin/write/end`), stage `pend/pend_ver` in NVS,
   `esp_ota_set_boot_partition`, `esp_restart()`.
6. Chip selection: each build embeds its manifest key — `classic` in
   `firmware/`, `c3` in `firmware-c3/` (via `QZ_OTA_CHIP_KEY` compile
   definition in `main/CMakeLists.txt`).

Resource cost: 4 KB static chunk buffer + 2 KB manifest buffer + 8 KB task
stack. Verified RAM-safe on both targets (build links clean; C3 has the
tighter heap and the largest app).

## 6. Node side (`reference-node/testnet.py`)

- `GET /api/v1/ota/manifest` — serves `DATA_DIR/ota/manifest.json` verbatim
  (404 with a clear JSON error if unpublished).
- `GET /api/v1/ota/bins/<file>` — strict filename allowlist
  (`[A-Za-z0-9._-]{1,64}`, no `..`, no separators) before anything touches
  the filesystem; serves verbatim, `application/octet-stream`, no-store.
- Deliberately **not** in `RELAY_PREFIXES` — each node serves its own copies
  (a test pins this so nobody re-adds it).
- Additive only: zero changes to existing endpoints, mining, or consensus.

## 7. Release tooling (`tools/ota-release.py`, stdlib-only)

```
genkey    one-time: write tools/ota-release-key.priv/.pub + regenerate
          firmware/main/ota_pubkey.h + firmware-c3/main/ota_pubkey.h
release   bins → sha256 → signed manifest + bins → DATA_DIR/ota/
verify    re-verify a manifest + on-disk bins (ops sanity check)
```

- Signing uses the `cryptography` package when available, with an embedded
  pure-python RFC 8032 fallback (stdlib-only, matches the node's ethos).
  Both paths are cross-verified in the tests, plus RFC 8032 §7.1 TEST 1.
- `reference-node/tests/test_ota_manifest.py` (22 tests): canonicalization,
  cross-impl agreement, tamper rejection, release flow end-to-end, live
  endpoint behavior incl. traversal attempts, relay-exclusion pin.
- `firmware-c3/tests/test_ota_manifest_host.c`: host build of the **actual
  firmware verify code** (`main/ed25519-lib/`) checking a real
  Python-signed manifest — the strongest cross-implementation proof:
  `cc test_ota_manifest_host.c ../main/ed25519-lib/{verify,ge,fe,sc,keypair,add_scalar,sha512_mbedtls}.c -lmbedcrypto`

## 8. Rollout plan

### Step 0 — merge + deploy the node first
The OTA endpoints are additive and inert until a manifest exists. Deploy the
node branch, place release artifacts, verify:

```
sudo systemctl restart saasclaw-node   # (per /srv deploy flow)
curl -s localhost:21100/api/v1/ota/manifest
python3 tools/ota-release.py verify --manifest <DATA_DIR>/ota/manifest.json
```

### Step 1 — the ONE-TIME USB flash per board (unavoidable)
The partition-table change cannot be installed over WiFi (the table being
replaced is the one the running OTA writer depends on). Each board gets:

```
# full flash via web flasher (https://quartzchain.net/flash) or esptool:
python -m esptool --chip esp32 write_flash @flash_args        # classic
python -m esptool --chip esp32c3 write_flash @flash_args      # C3
```

A **full** flash (bootloader + new partition table + app + blank otadata).
Wallet keys live in the `quartz` NVS partition — unchanged offset/size —
and the merged image does not write it, so **wallets survive the migration**
when flashing with `@flash_args` (no `--erase-all`). WiFi creds in default
NVS also survive. Still: the flasher UI's erase prompt stays off
(`new_install_prompt_erase: false`), and boards whose owners do erase-all
re-provision as new.

Per-board cost ≈ 2 min; the fleet is small (testnet), do it in one sitting.
Until a board is migrated it simply never sees an OTA (old firmware ignores
the new endpoint) — no deadline pressure, mixed fleet is safe.

### Step 2 — flasher manifests (regenerated on this branch)
- `site/tools/manifests/flash-full.json` → new merged bins
  (`quartz-esp32-merged-v08919.bin`, `quartz-c3-merged-v08918.bin`).
  Offsets unchanged (merged image, offset 0) — the *content* (new partition
  table + ota_0 app) is what changes.
- `site/tools/manifests/update-app-only.json` → kept pointing at the new
  app bins but **deprecated in the OTA era**: an app-only flash lands in
  `ota_0` while `otadata` may select `ota_1` — after the migration, boards
  should update via OTA, not via app-only reflash. Notes field says so.
- Built artifacts (gitignored, like all *.bin) to copy into
  `site/downloads/` at deploy time:
  - `firmware/quartz-esp32-merged-v08919.bin` (built: esptool merge of
    today's classic build — bootloader + partition table + blank otadata
    + app in ota_0; image ENDS at 0x1918b0, before the wallet NVS)
  - `firmware-c3/quartz-c3-merged-v08918.bin` (same, C3; ends 0x1b1290)
  - `firmware/build/quartz-miner.bin` → `quartz-v08919-classic.bin`
  - `firmware-c3/build/quartz-miner.bin` → `quartz-v08918-c3.bin`
  (the app bins double as the OTA binaries nodes serve — one copy serves
  the web flasher and `/api/v1/ota/bins/`.)

### Step 3 — first signed release (v1)
```
python3 tools/ota-release.py release \
    --ota-version 1 \
    --classic firmware/build/quartz-miner.bin \
    --c3 firmware-c3/build/quartz-miner.bin \
    --data-dir <node DATA_DIR>
rsync -a <DATA_DIR>/ota/ nodeN:<DATA_DIR>/ota/     # every board-serving node
```
A worked example (manifest signed with the release key over today's v089.19
/ v089.18-c3 builds) ships at `docs/ota-example/manifest.json`. Boards that
just got the USB flash run firmware equal to the v1 bins — manifest
`ota_version <= floor(0)`? No: floor is 0 right after migration, manifest
v1 > 0 ⇒ boards would re-download and re-flash the SAME version once,
then confirm and raise the floor to 1. Harmless but wasteful — to avoid
the pointless re-flash, publish v1 **after** the migration weekend instead,
with the first real delta (or bump `ota_version` to 2 with byte-identical
bins — signature covers content, boards confirm, floor rises, done).

### Release cadence (recommended)
- Node-side manifest updates can be frequent — boards only act when
  `ota_version` increases; nothing polls harder than every ~10 min/board.
- Firmware releases: only for real fixes/features (this is a testnet —
  no nightly churn). Each release = build both chips → `release` command →
  rsync to nodes → watch a canary board confirm → done.
- Keep a tiny `RELEASES.md` (or reuse this doc) noting ota_version →
  firmware versions mapping. Never re-publish a lower `ota_version` —
  roll FORWARD always (boards that confirmed a bad vN have floor=N).

### Key management
- `tools/ota-release-key.priv` lives on this build box only, gitignored,
  chmod 600. Back it up OFFLINE (it is the fleet's firmware identity;
  losing it means flashing the new pubkey header via USB per board — same
  cost as the migration flash, acceptable but annoying).
- Compromise response: generate a new keypair, USB-flash boards with the
  new pubkey header (one-time), bump `ota_version` well past the floor.
- No key escrow/kdk ceremony needed at testnet scale; revisit if/when
  mainnet hardware ships.

## 9. Risks & mitigations

| Risk | Mitigation |
|---|---|
| Power loss mid-write | `esp_ota_write` only touches the INACTIVE slot; active slot untouched until `set_boot_partition`. Loss mid-write = incomplete inactive slot → `esp_ota_end` validation fails → board boots as before. Loss between set-boot and first confirm ⇒ rollback (see next row) |
| New image can't reach node (bad WiFi change, AP down) | No confirm within 5 polls + any reboot ⇒ bootloader rollback to previous slot. The previous firmware then re-OTA's the same version later (floor never rose) |
| Manifest hostiles (MITM, evil node) | Signature fails → ignored, logged. Bin tamper → sha256 mismatch mid-stream → abort, no reboot. Traversal/junk names → 400 at the node |
| Malicious *signed* release (key compromise) | Out of band: rotate keys (USB flash new pubkey header). Same exposure as any signed-update scheme (Android/TUF-lite). Floor prevents silently re-serving old exploits |
| Slot exhaustion (app grows past 1.688 MiB) | `esp_ota_begin` refuses cleanly, current slot keeps booting. Watch `check_sizes` output per release (14%/13% free today) |
| otadata corruption (power loss exactly during slot switch) | Two redundant otadata sectors with CRC — IDF handles; worst case falls back to the higher valid seq |
| Nodes without manifest (old nodes, LAN farms mid-sync) | Endpoint 404s; board logs "no update", retries next window. Zero impact on mining |
| Mixed fleet during migration | Old firmware never requests `/api/v1/ota/*`; new firmware on a node without artifacts just finds nothing. Both directions safe |

## 10. What shipped on the branch

- `reference-node/testnet.py` — `/api/v1/ota/manifest` + `/api/v1/ota/bins/<file>`
- `reference-node/tests/test_ota_manifest.py` — 22 tests (node + tooling + crypto)
- `tools/ota-release.py` + `tools/ota-release-key.pub` (priv gitignored, exists locally)
- `firmware/` + `firmware-c3/`: `quartz_ota.c/.h`, `ota_pubkey.h`, new
  `partitions.csv`, rollback Kconfig (sdkconfig + defaults), hooks in
  `quartz_wifi.c`/`main.c`, `QZ_OTA_CHIP_KEY` per chip, version bumps
  (classic v089.19, C3 v089.18)
- Host test: `firmware-c3/tests/test_ota_manifest_host.c`
- Flasher manifests regenerated: `site/tools/manifests/flash-full.json`,
  `site/tools/manifests/update-app-only.json`
- Compile proof: both chips build clean on this box (ESP-IDF v5.3.1)
- Node tests: full suite green in `QUARTZ_STORAGE=json` **and** `sqlite`

## 11. Open items (for Norman)

1. Approve the branch → node deploy (yours).
2. Pick the migration weekend; boards need one USB/web-flash each.
3. Decide ota_version numbering for the first REAL OTA (v1 now vs v2 after
   migration — §8 Step 3).
4. `tools/ota-release-key.priv` — back it up somewhere offline today.
