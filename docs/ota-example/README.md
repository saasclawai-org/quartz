# OTA example release — v1 (worked example)

`manifest.json` here is the **first real signed OTA release**, produced by
`tools/ota-release.py` on 2026-12-13 with the release key
(`tools/ota-release-key.priv`, gitignored) and committed so the exact
canonical wire format + a live signature are visible to anyone implementing
against the endpoint.

```json
{"bins":{"c3":{"file":"quartz-v08918-c3.bin","sha256":"1be1f965…","size":1643152},
         "classic":{"file":"quartz-v08919-classic.bin","sha256":"0ac35227…","size":1513648}},
 "ota_version":1,"released_at":"2026-12-13T17:40:58Z",
 "signature":"3648bd15…"}
```

- Signed bytes = this file minus the trailing `,"signature":"<128 hex>"`
  with the root `}` re-appended (329 bytes) — see
  `docs/ota-design-20261213.md` §2 and the host test
  `firmware-c3/tests/test_ota_manifest_host.c`, which verifies exactly
  this fixture with the firmware's C ed25519 code.
- The bins it references are today's branch builds (classic v089.19 /
  C3 v089.18) — gitignored like all *.bin; copy them from
  `firmware/build/` + `firmware-c3/build/` into `site/downloads/` (and
  node `DATA_DIR/ota/`) at deploy time under the names above.

Verify anytime:

```
python3 tools/ota-release.py verify --manifest docs/ota-example/manifest.json
```
