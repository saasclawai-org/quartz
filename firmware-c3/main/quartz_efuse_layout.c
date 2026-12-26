/**
 * quartz_efuse_layout.c — v090.1 scheme-aware eFuse key layout (pure logic)
 *
 * The board fleet's eFuse CODING_SCHEME is factory-set and caps the usable
 * bytes per 256-bit key block:
 *   NONE   → 32 bytes/block
 *   3/4    → 24 bytes/block (last 8 bytes of the raw block hold parity)
 *   REPEAT → 16 bytes/block (each 16-byte half is a repeat of the first)
 *
 * v089.17-era provisioning assumed NONE and burned the whole 32-byte device
 * key into a single block (KEY0). On a 3/4 or REPEAT chip that burn FAILS
 * outright (Norman's 2026-12-12 catch). v090.1 reads the scheme first and
 * branches the layout:
 *
 *   Material packed sequentially into the key blocks (KEY0..KEYn) in this
 *   order: [32B pubkey hash] then [32B device key] (v090 design: hash=KEY0,
 *   key=KEY1 when the scheme is NONE):
 *
 *     NONE   (32B/blk): hash = KEY0[0:32]           key = KEY1[0:32]
 *                       → "v090-2blk", 2 blocks
 *     3/4    (24B/blk): hash = KEY0[0:24] + KEY1[0:8]
 *                       key  = KEY1[8:24] + KEY2[0:8] → "v090-3blk", 3 blocks
 *     REPEAT (16B/blk): hash = KEY0[0:16] + KEY1[0:16]
 *                       key  = KEY2[0:16] + KEY3[0:16] → "v090-4blk", 4 blocks
 *
 * Fit: classic ESP32 exposes 3 key blocks (KEY0..KEY2), so REPEAT (4 blocks
 * needed) cannot hold both items → the layout returns "does not fit" and the
 * caller must FAIL LOUDLY and stay unprovisioned. ESP32-C3 exposes 6 key
 * blocks (KEY0..KEY5) — every scheme fits.
 *
 * This file is deliberately free of ESP-IDF includes so the layout logic is
 * unit-testable on the host (firmware/test/test_quartz_firmware.c).
 */

#include "quartz_efuse_layout.h"
#include <string.h>

int quartz_efuse_layout_for_scheme(int scheme, int n_key_blocks, qz_efuse_layout_t *out) {
    if (!out || n_key_blocks <= 0) return QZ_EFUSE_LAYOUT_ERR_ARGS;

    memset(out, 0, sizeof(*out));
    out->scheme = scheme;

    int usable;
    switch (scheme) {
        case QZ_EFUSE_SCHEME_NONE:   usable = 32; break;
        case QZ_EFUSE_SCHEME_3_4:    usable = 24; break;
        case QZ_EFUSE_SCHEME_REPEAT: usable = 16; break;
        default:
            return QZ_EFUSE_LAYOUT_ERR_UNKNOWN_SCHEME;
    }
    out->usable_bytes = (uint8_t)usable;

    /* Sequential packing: hash first, then key. Offsets within a block stay
     * below `usable` so the burn never touches parity/repeat regions. */
    uint8_t blk = 0, off = 0;
    int nseg = 0;

    /* ---- pubkey hash (32B) ---- */
    nseg = 0;
    uint8_t remaining = 32;
    while (remaining > 0) {
        if (blk >= n_key_blocks) return QZ_EFUSE_LAYOUT_ERR_DOES_NOT_FIT;
        uint8_t take = (uint8_t)(usable - off < remaining ? usable - off : remaining);
        out->hash_seg[nseg].blk = blk;
        out->hash_seg[nseg].off = off;
        out->hash_seg[nseg].len = take;
        nseg++;
        off += take;
        if (off >= usable) { off = 0; blk++; }
        remaining -= take;
    }
    out->hash_nseg = (uint8_t)nseg;

    /* ---- device key (32B) ---- */
    nseg = 0;
    remaining = 32;
    while (remaining > 0) {
        if (blk >= n_key_blocks) return QZ_EFUSE_LAYOUT_ERR_DOES_NOT_FIT;
        uint8_t take = (uint8_t)(usable - off < remaining ? usable - off : remaining);
        out->key_seg[nseg].blk = blk;
        out->key_seg[nseg].off = off;
        out->key_seg[nseg].len = take;
        nseg++;
        off += take;
        if (off >= usable) { off = 0; blk++; }
        remaining -= take;
    }
    out->key_nseg = (uint8_t)nseg;

    out->blocks_used = (uint8_t)(blk + (off > 0 ? 1 : 0));
    return QZ_EFUSE_LAYOUT_OK;
}

void quartz_efuse_pack_item(const qz_efuse_layout_t *l, int is_key,
                            const uint8_t data[32], uint8_t blocks[][32]) {
    if (!l) return;
    int nseg = is_key ? l->key_nseg : l->hash_nseg;
    const qz_efuse_seg_t *segs = is_key ? l->key_seg : l->hash_seg;
    uint8_t src = 0;
    for (int i = 0; i < nseg; i++) {
        memcpy(blocks[segs[i].blk] + segs[i].off, data + src, segs[i].len);
        src += segs[i].len;
    }
}

void quartz_efuse_unpack_item(const qz_efuse_layout_t *l, int is_key,
                              const uint8_t blocks[][32], uint8_t out[32]) {
    if (!l) return;
    memset(out, 0, 32);
    int nseg = is_key ? l->key_nseg : l->hash_nseg;
    const qz_efuse_seg_t *segs = is_key ? l->key_seg : l->hash_seg;
    uint8_t dst = 0;
    for (int i = 0; i < nseg; i++) {
        /* Only read from the usable region — 3/4 blocks carry parity in the
         * upper 8 bytes, REPEAT blocks repeat the lower half. */
        for (uint8_t b = 0; b < segs[i].len; b++) {
            uint8_t byte_off = (uint8_t)(segs[i].off + b);
            out[dst++] = (byte_off < l->usable_bytes)
                         ? blocks[segs[i].blk][byte_off] : 0;
        }
    }
}

void quartz_efuse_layout_name(const qz_efuse_layout_t *l, char out[16]) {
    if (!l || !out) return;
    switch (l->scheme) {
        case QZ_EFUSE_SCHEME_NONE:   snprintf(out, 16, "v090-2blk"); break;
        case QZ_EFUSE_SCHEME_3_4:    snprintf(out, 16, "v090-3blk"); break;
        case QZ_EFUSE_SCHEME_REPEAT: snprintf(out, 16, "v090-4blk"); break;
        default:                     snprintf(out, 16, "unfit");    break;
    }
}

const char *quartz_efuse_scheme_name(int scheme) {
    switch (scheme) {
        case QZ_EFUSE_SCHEME_NONE:   return "NONE";
        case QZ_EFUSE_SCHEME_3_4:    return "3/4";
        case QZ_EFUSE_SCHEME_REPEAT: return "REPEAT";
        default:                     return "?";
    }
}

bool quartz_efuse_layout_is_legacy(const uint8_t blocks[][32], int usable_bytes) {
    /* Legacy v089.x layout: device key sits in KEY0, KEY1 untouched. */
    if (!blocks) return false;
    bool key0_has_data = false;
    for (int i = 0; i < usable_bytes; i++) {
        if (blocks[0][i] != 0) { key0_has_data = true; break; }
    }
    if (!key0_has_data) return false;
    for (int i = 0; i < usable_bytes; i++) {
        if (blocks[1][i] != 0) return false;  /* KEY1 written → v090 layout */
    }
    return true;
}
