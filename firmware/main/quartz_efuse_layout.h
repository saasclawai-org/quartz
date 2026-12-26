/**
 * quartz_efuse_layout.h — v090.1 scheme-aware eFuse key layout (pure logic)
 *
 * See quartz_efuse_layout.c for the full design. Pure C, no ESP-IDF deps —
 * shared by the firmware and the host-side test suite.
 */

#ifndef QUARTZ_EFUSE_LAYOUT_H
#define QUARTZ_EFUSE_LAYOUT_H

#include <stdint.h>
#include <stdbool.h>
#include <stdio.h>

/* CODING_SCHEME values (esp_efuse_coding_scheme_t on ESP32 / ESP32-C3) */
#define QZ_EFUSE_SCHEME_NONE    0
#define QZ_EFUSE_SCHEME_3_4     1
#define QZ_EFUSE_SCHEME_REPEAT  2

/* Layout result codes */
#define QZ_EFUSE_LAYOUT_OK              0
#define QZ_EFUSE_LAYOUT_ERR_ARGS        (-1)
#define QZ_EFUSE_LAYOUT_ERR_UNKNOWN_SCHEME (-2)
#define QZ_EFUSE_LAYOUT_ERR_DOES_NOT_FIT   (-3)

/* Max segments per item: REPEAT splits 32B into 2 blocks → 2 segments */
#define QZ_EFUSE_MAX_SEGS 2

typedef struct {
    uint8_t blk;   /* 0-based key-block index (0 → EFUSE_BLK_KEY0) */
    uint8_t off;   /* byte offset inside the 32-byte block (always < usable) */
    uint8_t len;
} qz_efuse_seg_t;

typedef struct {
    int     scheme;         /* QZ_EFUSE_SCHEME_* */
    uint8_t usable_bytes;   /* usable data bytes per 256-bit block */
    uint8_t blocks_used;    /* contiguous key blocks consumed (from KEY0) */
    uint8_t hash_nseg;      /* pubkey-hash segments (32B item) */
    uint8_t key_nseg;       /* device-key segments (32B item) */
    qz_efuse_seg_t hash_seg[QZ_EFUSE_MAX_SEGS];
    qz_efuse_seg_t key_seg[QZ_EFUSE_MAX_SEGS];
} qz_efuse_layout_t;

/**
 * Build the layout for a CODING_SCHEME.
 *
 * @param scheme       CODING_SCHEME raw value (0/1/2)
 * @param n_key_blocks number of key blocks the chip exposes
 *                     (classic ESP32: 3 → KEY0..KEY2, ESP32-C3: 6)
 * @param out          filled layout on success
 * @return QZ_EFUSE_LAYOUT_OK, ERR_UNKNOWN_SCHEME (fail loud, don't burn),
 *         ERR_DOES_NOT_FIT (scheme cannot hold 64B material — fail loud),
 *         ERR_ARGS
 */
int quartz_efuse_layout_for_scheme(int scheme, int n_key_blocks, qz_efuse_layout_t *out);

/** Scatter a 32-byte item into per-block images (blocks[blk][off..]). */
void quartz_efuse_pack_item(const qz_efuse_layout_t *l, int is_key,
                            const uint8_t data[32], uint8_t blocks[][32]);

/** Gather a 32-byte item from per-block images (parity regions ignored). */
void quartz_efuse_unpack_item(const qz_efuse_layout_t *l, int is_key,
                              const uint8_t blocks[][32], uint8_t out[32]);

/** Layout short name: "v090-2blk" / "v090-3blk" / "v090-4blk" / "unfit". */
void quartz_efuse_layout_name(const qz_efuse_layout_t *l, char out[16]);

/** Scheme display name: "NONE" / "3/4" / "REPEAT" / "?". */
const char *quartz_efuse_scheme_name(int scheme);

/**
 * Legacy detection (v089.x boards): KEY0 carries data while KEY1 is empty.
 * @param blocks       per-block 32-byte images (raw read-back)
 * @param usable_bytes usable bytes for the chip's scheme
 */
bool quartz_efuse_layout_is_legacy(const uint8_t blocks[][32], int usable_bytes);

#endif /* QUARTZ_EFUSE_LAYOUT_H */
