# QIP-0003: RETRACTED — never accepted

- **Status: RETRACTED 2026-12-27 14:20 UTC, before any acceptance review.**
- Proposed root cause (firmware SLIP-0010 master HMAC key_len 14 vs 12) was
  **falsified by a cheap discriminating test**: HMAC-SHA512 zero-pads its key
  to the 128-byte block, so a 12-byte key followed by NULs and a 14-byte key
  produce byte-identical padded keys and identical digests. Verified
  computationally. Firmware v060+, the Android app, and the web wallet derive
  identical keys from identical mnemonics — the proposed "standard vs legacy
  address" split does not exist.
- Consequence (good news): paper-seed recovery in any standard tool reaches
  the board's funds. No recovery catastrophe.
- Audit trail: draft commit `b1e0ea3`, revert commit `f8ea416`, this note.
- Remaining open question (tracked separately, not a QIP): why the Android
  app's seed-verify reports NO MATCH for the board's own paper words. Early
  observations: the R23zHS… address string decodes with an INVALID
  double-SHA256 checksum while QsUY… validates, so the string itself is
  suspect (transcription/display artifact). Investigation continues.
