/**
 * quartz_ota.h — Signed-manifest OTA updates (2026-12-13, P2)
 *
 * Boards keep firmware current by polling the node they already mine on:
 *
 *   GET /api/v1/ota/manifest         → signed manifest (Ed25519)
 *   GET /api/v1/ota/bins/<file>      → raw firmware image
 *
 * Schedule: one check on boot (once WiFi is up), then on every 20th
 * successful work poll (~9-10 min at the ~28s poll cadence). The OTA task
 * runs ALONGSIDE the mining loop, never inside it — mining only bumps a
 * counter (quartz_ota_note_work_poll).
 *
 * Safety model:
 *   - signature: Ed25519 over the canonical manifest JSON minus the
 *     "signature" field, verified with QZ_OTA_PUBKEY baked in at build
 *     time (see tools/ota-release.py). A bad signature means bad node —
 *     nothing is downloaded.
 *   - sha256: verified incrementally WHILE streaming into the inactive
 *     slot; mismatch aborts before reboot.
 *   - monotonic floor: NVS qz_ota/floor — manifests with ota_version
 *     <= floor are refused; the floor rises ONLY after the new firmware
 *     self-confirms (5 consecutive successful work polls).
 *   - bootloader rollback: CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE puts the
 *     new slot in PENDING_VERIFY; if it can't reach a node and confirm,
 *     the next reboot falls back to the previous slot.
 */

#ifndef QZ_OTA_H
#define QZ_OTA_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Create the OTA background task (idempotent). Call once from app_main. */
void quartz_ota_start(void);
void quartz_ota_force_check(void);   /* manual `update` command */

/* Mining/HTTP layer hooks (cheap, call from any task): */
void quartz_ota_note_work_poll(void);    /* one successful work fetch */
void quartz_ota_note_poll_failed(void);  /* a work fetch failed */

#ifdef __cplusplus
}
#endif

#endif /* QZ_OTA_H */
