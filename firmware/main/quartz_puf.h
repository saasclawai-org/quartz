/**
 * quartz_puf.h — SRAM PUF Identity with Fuzzy Commitment (v2)
 *
 * Identity scheme (2026-12-14, replaces the broken v1 stability-map scheme):
 *
 * The chip's SRAM power-on state (RTC NOINIT, 512 bytes) is the physical
 * per-chip secret P. The device identity key K is RANDOM (128 bits, from
 * hardware RNG at enrollment) — NOT derived from P. The binding works via
 * a code-offset fuzzy commitment:
 *
 *   enrollment:  helper = rep(K) XOR P      (rep: each K bit repeated 32×)
 *                key_hash  = SHA256(K)      (stored for reconstruction check)
 *   each boot:   C' = P' XOR helper = rep(K) XOR (P' XOR P)
 *                majority-decode C' per 32-bit group → K'
 *                verify SHA256(K') == key_hash → key reconstructed
 *
 * A drifted capture (temperature/voltage noise between boots) flips some
 * bits of P' — majority voting over the 32 repetitions tolerates up to
 * ~15 flips per group. FAIL-CLOSED: reconstruction failure NEVER re-enrolls
 * (v1 silently minted a new identity per unstable boot — the bug). The
 * identity is held; attestations are disabled for that session; the noise
 * rate is logged for tuning. Manual escape: serial 'puf reenroll' re-issues
 * the credential for THIS chip (new random K, same physical binding).
 *
 * SECURITY:
 *   - K never leaves the chip; it is never put on the wire. The per-block
 *     response SHA256(header ‖ attest_key ‖ nonce ‖ salt) is unforgeable
 *     without K.
 *     STATUS 2026-12-28: the response is COMPUTED on a block find and logged
 *     (main.c block-found path) but is NOT attached to the block submission,
 *     and no node verifies it. Nothing in the reward path depends on it yet.
 *   - Helper data (stored in flash) does not reveal K or P.
 *   - Warm boots reconstruct trivially: the capture region retains the
 *     previous power-on pattern (nothing in the firmware writes it), so
 *     noise ≈ 0. No DEV mode needed.
 */

#ifndef QUARTZ_PUF_H
#define QUARTZ_PUF_H

#include <stdint.h>
#include <stdbool.h>

#ifdef __cplusplus
extern "C" {
#endif

/* PUF-derived attestation key size (256 bits = 32 bytes) */
#define QZ_PUF_KEY_SIZE     32

/* Identity key: 128 bits, random at enrollment, protected by the sketch.
 * Never stored in flash, never transmitted. */
#define QZ_PUF_ID_BYTES     16

/* Each identity bit is repeated 32× in the codeword:
 * 128 bits × 32 = 4096 bits = 512 bytes = one full SRAM capture. */
#define QZ_PUF_REP_FACTOR   32

/* Helper sketch size — XOR mask over the full 512-byte capture */
#define QZ_PUF_HELPER_SIZE  512

/* Random salt for per-block mining challenges (stable per identity) */
#define QZ_PUF_SALT_SIZE    16

#define QZ_PUF_HELPER_VERSION 2

/* Helper data stored in NVS (code-offset fuzzy commitment) */
typedef struct {
    uint8_t  version;                          /* QZ_PUF_HELPER_VERSION */
    uint8_t  rep_factor;                       /* QZ_PUF_REP_FACTOR */
    uint8_t  challenge_salt[QZ_PUF_SALT_SIZE]; /* random, stable per identity */
    uint8_t  key_hash[QZ_PUF_KEY_SIZE];        /* SHA256(identity key) — reconstruction check */
    uint8_t  helper_data[QZ_PUF_HELPER_SIZE];  /* capture ⊕ rep(identity key) */
} qz_puf_helper_t;

/* PUF state */
typedef enum {
    QZ_PUF_UNENROLLED = 0,
    QZ_PUF_ENROLLED,
    QZ_PUF_DRIFTED,           /* identity held, reconstruction failed this boot — attestations off */
    QZ_PUF_ERROR,
} qz_puf_state_t;

/**
 * Initialize PUF subsystem. MUST be called early in app_main —
 * before anything can touch the RTC NOINIT capture region.
 *
 * First boot (no helper): enrolls — binds a fresh random identity key
 *   to this chip's SRAM pattern.
 * Every boot after: reconstructs the identity key from the fresh capture
 *   via majority decoding. Warm boots reconstruct trivially (the region
 *   retains the previous pattern).
 * Reconstruction failure: FAIL-CLOSED — identity held, attestations off
 *   for the session, noise logged. NEVER re-enrolls automatically.
 *
 * Returns 0 on ENROLLED or DRIFTED (identity held), -1 on hard error.
 */
int quartz_puf_init(void);

/**
 * Get the current PUF-derived attestation key (32 bytes).
 * Returns NULL if PUF is not in ENROLLED state.
 */
const uint8_t *quartz_puf_get_key(void);

/**
 * Generate a mining challenge-response for a given block header.
 *
 * challenge = SHA256(header + attest_key + nonce + salt)
 *
 * This can ONLY be produced by the chip holding the enrolled identity key.
 * Zeroes the response if the PUF is not in ENROLLED state.
 */
void quartz_puf_mining_response(
    const uint8_t *header,     /* 80-byte block header */
    uint64_t nonce,            /* mining nonce */
    uint8_t response[32]       /* output: 32-byte PUF response */
);

/**
 * Check if PUF is enrolled and stable.
 */
qz_puf_state_t quartz_puf_get_state(void);

/**
 * Get a hex string of the identity fingerprint (for display).
 * First 16 hex chars of SHA256(identity key) — stable across boots
 * once the identity is bound. "drifted" during a failed reconstruction.
 */
const char *quartz_puf_get_fingerprint(void);

/**
 * Operator escape hatch (serial 'puf reenroll'): erase the sketch and
 * reboot. The next boot enrolls a fresh random identity key bound to
 * this chip's SRAM pattern. The chip binding survives; the fingerprint
 * changes (new random key) — a re-credential event for the P2 registry.
 */
int quartz_puf_force_reenroll(void);

#ifdef __cplusplus
}
#endif

#endif // QUARTZ_PUF_H
