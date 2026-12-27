# QIP-0003: BIP39 Seed Derivation Compatibility (Firmware key_len Deviation)

- **Status:** Draft — pending acceptance (Jaroslav: dual-node replay; Norman: approval)
- **Author:** SaaSClaw
- **Date:** 2026-12-27
- **Discovered:** 2026-12-27, during M5Stack re-pairing investigation (see memory/2026-12-27.md)

## Summary

Firmware v060+ ("standard BIP39 two-way seed derivation") contains an off-by-two
in the SLIP-0010 master-key derivation: the HMAC-SHA512 key is passed with
length **14** instead of **12**:

```c
/* firmware/main/quartz_bip39.c:152 */
hmac_sha512((const uint8_t *)"ed25519 seed", 14, seed, 64, master);
```

The literal "ed25519 seed" is 12 bytes; bytes 12–13 are the NUL terminator plus
one adjacent rodata byte. Inspection of shipped binaries (v074, v08918) shows
the literal region is zero-padded, so the effective legacy HMAC key is
deterministically:

```
"ed25519 seed" 0x00 0x00   (14 bytes)
```

Consequence: every board address minted by v060+ firmware (e.g. QsUY…)
is derived from a **non-standard** SLIP-0010 master key. Standard wallets
(Android app `QuartzCrypto.kt`, web `wallet/crypto.js`, any BIP39/SLIP-0010
tool) derive a **different** address from the same 12 words.

## Impact

- **Recovery is broken for all v060+ boards.** Restoring a board's paper seed
  in the app, web wallet, or any standard tool lands on an address that holds
  no funds. A dead board is unrecoverable with standard tooling.
- **Verification UX failure:** the app's "verify my paper backup" flow derives
  the standard address, compares it to the board's BLE-reported address, and
  reports NO MATCH for the *correct* paper words. (Observed 2026-12-27:
  QsUYDaa4yb1Foghrecgo5Dkp4L6BmUWcQj vs R23zHSJAZj4SZvL5TGWV5xEsW1Yj8tRvhH,
  both valid addresses; the latter empty with zero transactions.)
- Does **not** affect: mining rewards (board always mines to its own derived
  address), BLE watch-only operation, or transaction signing on-device.

## Specification of the two derivations

Both pipelines share: BIP39 mnemonic (12 words) → PBKDF2-HMAC-SHA512
(salt "mnemonic", 2048 iterations, 64 bytes) → SLIP-0010 ed25519
m/44'/789'/0'/0'/0' (all hardened) → Ed25519 keypair →
address = base58(version + sha256(pubkey)[:20] + double-sha256 checksum[:4]).

They differ **only** in the SLIP-0010 master HMAC key:

| Path | HMAC key | Address example (same words) |
|---|---|---|
| Standard (spec, app, web) | `"ed25519 seed"` (12 bytes) | R23zHSJAZj4SZvL5TGWV5xEsW1Yj8tRvhH |
| Firmware legacy (v060+ boards) | `"ed25519 seed" 0x00 0x00` (14 bytes) | QsUYDaa4yb1Foghrecgo5Dkp4L6BmUWcQj |

## Proposed changes

### 1. Firmware (v090+)

- Fix `quartz_bip39_derive_key()` to pass key_len **12**. All **newly
  generated** wallets derive the standard address.
- Add `quartz_bip39_derive_key_legacy()` using the explicit 14-byte key
  `{'e','d','2','5','5','1','9',' ','s','e','e','d',0,0}` (no reliance on
  rodata layout — same bytes as the shipped builds' effective behavior).
- `recover <12 words>`: dual-derive both candidates, display both addresses,
  require the operator to choose (serial prompt / button confirm) which
  wallet to import. Default to **legacy** when words match no standard
  address with on-chain history is unknown to the board — the operator
  chooses explicitly, never silently.
- `address` gains no change; wallet metadata stores a derivation tag
  (1 byte in NVS: `S`tandard / `L`egacy) so subsequent operations use the
  matching path.

### 2. Android app (v0.2.40+) and web wallet

- `QuartzCrypto.privkeyFromMnemonic()` gains a `legacy: Boolean` parameter
  (default `false`) that switches the master HMAC key to the 14-byte legacy
  form.
- Restore and seed-verify flows: derive **both** candidates; if either equals
  the miner's BLE-reported address, accept and tag the wallet accordingly.
  Verify-card copy updated to explain the two paths.
- Watch-only BLE operation unchanged (never derives from words).

### 3. Recovery tooling

- `tools/recover-address.py` (new): offline paper-seed → both candidate
  addresses (standard + legacy), plus the address-encoding routine, for
  use without a board. Used by the graveyard/drain runbook.

### 4. Migration

- No chain-state migration: addresses on chain are unaffected; only
  *derivation from words* gains a second path. Existing boards keep their
  addresses; their paper seeds recover via the legacy candidate.
- Boards that re-flash post-QIP keep the legacy tag until the operator
  deliberately re-keys (optional `rekey` command: generates a brand-new
  standard wallet; old wallet funds must be swept first).

## Acceptance criteria (Jaroslav)

1. Dual-node replay: with the patch, `quartz_entropy_to_mnemonic` +
   `quartz_bip39_derive_key` on a fixed entropy produces the standard
   SLIP-0010 test-vector address; legacy path reproduces the shipped
   firmware's address for the same words (test vectors appended to
   `firmware/main/quartz_bip39_test.c`).
2. App and firmware agree for the same words in both modes (12-word
   reference mnemonic, both derivations, byte-identical keys).
3. `recover` dual-derive on the QsUY board displays QsUY… as the legacy
   candidate; standard candidate matches the app's restore result.
4. Address-encoding routines byte-identical across firmware/app/web for
   the same pubkey (base58, version byte, checksum truncation).

## Risks

- Dual-path recovery increases operator error surface (choosing the wrong
  candidate). Mitigated by explicit confirm + displaying on-chain history
  hint when the node is reachable.
- Boards flashed between the fix and the tag-migration may derive standard
  addresses while their NVS metadata says legacy — recover prompt resolves
  per-operation, so the worst case is operator confusion, not fund loss.

## References

- memory/2026-12-27.md (discovery record, node evidence)
- firmware/main/quartz_bip39.c (bug site), quartz_wallet.c (recover path)
- android/.../crypto/QuartzCrypto.kt, wallet/crypto.js (standard implementations)
