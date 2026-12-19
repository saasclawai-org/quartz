# Quartz OTA over IPFS — design spec

Status: DESIGN — Norman directive 2026-12-19 ("IPFS a requirement of the node install"). Jaroslav review pending before implementation.
Scope: firmware release distribution — manifest format, pin lifecycle, signing flow, node-install integration.

## 1. Baseline (what exists today)

- Every node serves OTA from its local dir: `/api/v1/ota/manifest` + `/api/v1/ota/bins/<file>` (testnet.py; `DATA_DIR/ota/`).
- The boards: OTA check on boot + every 20 work polls; verify the Ed25519 signature (pubkey baked in, `ota_pubkey.h`) + the `ota_version` floor + sha256 while streaming into the inactive slot; bootloader rollback on failed confirmation; self-confirm after 5 clean work polls.
- The seed's ota dir is the release source of truth. Gateway operators copy bins to their nodes **by hand** — the distribution gap.
- The manifest (ota_version 5): `{"bins":{"c3":{file,sha256,size},"classic":{...}},"ota_version","released_at","signature"}` — Ed25519-signed, canonical JSON (~700 bytes).

## 2. Goal

- Release propagation without manual bin copies: any node pulls new firmware **by CID** from the swarm.
- Content-addressed integrity: CID + sha256 + Ed25519 — three independent checks.
- The boards unchanged: they still fetch from their node's existing endpoints.
- **IPFS as a required node-install component** (Norman directive): every node install provisions IPFS connectivity — a local kubo daemon where hardware allows, an IPFS HTTP-gateway fetch path where it doesn't.
- Airgap-safe preserved: no IPFS reachable = the node serves its local dir exactly as today.

## 3. Node tiers (the IPFS requirement, tiered)

- **Tier A — full IPFS node**: seed + farm gateway nodes with ≥2 GB RAM. Runs kubo (systemd `ipfs.service`), pins releases, serves the IPFS HTTP gateway on the LAN, participates in the swarm (the bins are public artifacts).
- **Tier B — miner gateways without daemon budget** (Pi Zero 2 W, 512 MB — quartz-node + gateway duties already fill it): NO local kubo. The node code fetches bins by CID over HTTP from the source chain (§5) and caches locally. LAN boards still get bins from the node's existing endpoint.
- **The install requirement**: install.sh provisions Tier A or Tier B by hardware check (RAM + existing daemon). Both tiers satisfy "IPFS required" — connectivity to the content-addressed release swarm.

## 4. Release flow (publish side)

1. Build the app bins, both variants (the existing idf.py flow).
2. `ipfs add --cid-version 1 --raw-leaves <bin>` → one CID per variant (raw-leech: immutable file, no DAG overhead).
3. Pin: `ipfs pin add` on the release authority.
4. Manifest v6: add `"cid"` per bin (next to file/sha256/size); bump `ota_version`; `released_at`.
5. Sign: Ed25519 over the canonical manifest (the existing release key — Phase 1 traces + secures its storage).
6. Distribute: commit the bins + manifest to the seed's ota dir; the seed pins; farm nodes pull by CID on their next check.
7. The flasher + download page update in the same release (the browser flasher remains the fresh-install path).

## 5. Fetch flow (node side, per OTA check)

Ordered sources:
1. Local ota dir cache (airgap, instant)
2. Local kubo daemon (Tier A): `ipfs get <cid>` or the daemon's localhost HTTP gateway
3. The upstream node's HTTP bins endpoint (today's path — always works)
4. Configured IPFS HTTP gateways (Tier B primary; Tier A extra redundancy)

On fetch: sha256 verify (existing) + the CID match (the address IS the content) → cache to the local ota dir + pin → serve LAN boards.

Failure semantics: all sources fail → keep serving the local dir; the boards keep the current version — the same no-CDN resilience as today.

## 6. Pin lifecycle

- Release pins: permanent on the release authority + Tier A nodes that fetch.
- Retention: keep the last 3 release versions per variant; unpin older. Fresh installs come from the flasher/download page (always latest); on-board rollback uses the OTHER flash slot (ota_1) — **no network bins needed for rollback**.
- The pin-service tie-in (P2 economics): third-party pinning of release bins as a paid service through the existing pay-to-pin market — farmers/holders earn QZ for serving firmware to the swarm. Design deferred; this spec reserves the flow.

## 7. Trust model

- The manifest: Ed25519 (the release key) — boards reject unsigned/mismatched manifests (unchanged).
- The bins: sha256 (manifest) + the CID (content-address) — a node relaying wrong bytes fails the hash and is discarded.
- Nodes are **untrusted relays**: they can withhold (liveness) but cannot tamper (integrity).
- The release key: single-signer on the release authority for now; key custody / threshold signing = P2 governance (Jaroslav review item).

## 8. Implementation phases

- **Phase 1 (small)**: the release script — build → add → pin → manifest v6 → sign → commit to the seed's ota dir. Trace + secure the OTA signing key storage.
- **Phase 2 (moderate)**: the node fetch layer — testnet.py's OTA check gains the CID fetch with the §5 source chain + the local pin.
- **Phase 3 (small)**: install integration — Pi bundle install.sh + farm setup docs provision IPFS per §3 (kubo install + systemd unit + tier detection).
- **Phase 4 (P2 economics)**: the pin-service release-pinning market.

## 9. Open questions (Jaroslav review)

1. Release-key custody: single-signer vs threshold — and where the key lives (seed env? signing HSM?).
2. Tier B boundary: is the Pi Zero 2 W really too tight for kubo, or is a low-power profile acceptable?
3. Pin retention: last-3-per-variant enough? Who pays for third-party pins (P2)?
4. Public swarm vs Quartz-only private swarm: the bins are public — join the public network for free redundancy, or run a peers-known swarm for tighter control?
5. Metered connections: should nodes have a "fetch from the local node only" mode (bandwidth caps)?

## 10. What this does NOT change

- The boards: no firmware changes for the IPFS layer (the OTA client flow is identical).
- The LAN serving: `/api/v1/ota/bins` + the airgap story.
- The trust anchors: Ed25519 + sha256.
- The flasher: the browser install remains the fresh-install path.

## 11. Roadmap: quartzchain.net on IPFS (Norman directive 2026-12-19)

The end state: the **site itself** hosted on IPFS, held up by the node
swarm — the network serves its own website.

- The site build → `ipfs add` (the static tree) → IPNS publish (the
  mutable name) + DNSLink (`_dnslink.quartzchain.net` TXT → the IPNS
  name) — the domain resolves to content the swarm holds.
- The nodes pin the site root CID (Tier A nodes serve the gateways;
  every node that fetches pins a copy — the swarm holds it).
- The gateway front: nginx falls back to the IPFS gateway; public IPFS
  gateways serve the site when the VPS is down.
- Phased: (a) mirror the site to IPFS alongside the VPS (zero-risk
  redundancy), (b) DNSLink cutover with the VPS as the primary origin,
  (c) the swarm holds the primary copy.
- The OTA bins and the site: the same release pipeline (the bins + the
  site artifacts in one IPFS publish).
- The Pi Zero tier: miner gateways serve the site to their LAN via the
  existing local HTTP paths — no kubo needed (the same Tier B fetch
  semantics).

## 12. First IPFS release (shipped 2026-12-19, Phase 1 complete)

- ota_version **6** live on the seed: v089.25 C3 + v089.24 classic (the
  portal-first firmware).
- CIDs: c3 `bafybeicvu5yzgo2wy6cvntwrv6uzq6sxwlzoeqdlzl524yf4ogpmymsyuu`,
  classic `bafybeiez73ndg7w37unbl5b57bq2h6iynm6ccglfgogtrk77q6anbznwoe`
  (CIDv1 raw-leaves, pinned).
- Signature verified, both bins sha256 OK, the seed serves the manifest
  with the CIDs.
- The release tool: `tools/ota-release.py release` gains the ipfs
  add+pin step (the `--no-ipfs` escape for airgap releases).
- Fleet propagation: boards polling the seed pick up ota_version 6 on
  their next check (the NVS floor is 5); LAN gateways sync their ota
  dirs (rsync) or pull by CID once Phase 2 lands.

**Phase a DONE (2026-12-19):** the docroot mirrored — root CID
`bafybeiailmo74fpgzy6giqsi46i4dhar4oehtwgsa7t5zawa4l63tm6suy` (1.3 GB,
579 files, pinned; includes the firmware source + downloads + wallet PWA
— the repo IS the site, so the source publishes with it). Gateway-served
verified: flash.html, the bins, the wallet dir all 200 via the local
gateway. Wired: `tools/ota-release.py site` re-mirrors + records the CID
(tools/site-mirror-cid.txt) on every site deploy. Next: the DNSLink
cutover (Phase b — the Cloudflare TXT via API).
