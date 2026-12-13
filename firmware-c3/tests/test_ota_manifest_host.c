
/*
 * Host test for the OTA manifest verify path — compiles the ACTUAL firmware
 * Ed25519 (main/ed25519-lib) and verifies a manifest signed by the reference
 * release tool (tools/ota-release.py). This is the cross-implementation
 * proof: python signs → firmware C code verifies.
 *
 * Build & run (from this dir):
 *   cc test_ota_manifest_host.c ../main/ed25519-lib/verify.c \
 *       ../main/ed25519-lib/ge.c ../main/ed25519-lib/fe.c \
 *       ../main/ed25519-lib/sc.c ../main/ed25519-lib/keypair.c \
 *       ../main/ed25519-lib/add_scalar.c \
 *       ../main/ed25519-lib/sha512_mbedtls.c -lmbedcrypto -o test_ota_host
 *   ./test_ota_host
 *
 * Fixture (ota_host_fixture.h) is generated from docs/ota-example/manifest.json
 * — release v1 signed 2026-12-13 with tools/ota-release-key.priv.
 */
#include <stdio.h>
#include <string.h>
#include <stdlib.h>
#include "../main/ota_pubkey.h"
#include "../main/ed25519-lib/ed25519.h"
#include "ota_host_fixture.h"

static int unhex_str(const char *hex, unsigned char *out, size_t out_max) {
    size_t n = strlen(hex);
    if (n / 2 > out_max) return -1;
    for (size_t i = 0; i < n / 2; i++) {
        unsigned b;
        if (sscanf(hex + i * 2, "%2x", &b) != 1) return -1;
        out[i] = (unsigned char)b;
    }
    return (int)(n / 2);
}

/* Mirror of quartz_ota.c ota_signature_split: signed payload = everything
 * before ,"signature":" plus the root '}' the comma replaced. */
static int reconstruct_payload(const char *wire, unsigned char *out,
                               size_t out_max, size_t *payload_len) {
    const char *sig_key = strstr(wire, "\"signature\"");
    if (!sig_key || sig_key <= wire || sig_key[-1] != ',') return -1;
    size_t plen = (size_t)(sig_key - wire - 1);
    if (plen + 1 > out_max) return -1;
    memcpy(out, wire, plen);
    out[plen] = '}';
    *payload_len = plen + 1;
    return 0;
}

int main(void) {
    int failures = 0;
    unsigned char sig[64], pubfile[32], payload[1024], wire_payload[1024];
    size_t wire_payload_len = 0;

    /* --- 1. RFC 8032 §7.1 TEST 1 (ground truth for the C lib) --- */
    {
        /* seed/pub/sig from RFC 8032 (empty message) */
        const char *rfc_pub_hex =
            "d75a980182b10ab7d54bfed3c964073a"
            "0ee172f3daa62325af021a68f707511a";
        const char *rfc_sig_hex =
            "e5564300c360ac729086e2cc806e828a"
            "84877f1eb8e5d974d873e06522490155"
            "5fb8821590a33bacc61e39701cf9b46b"
            "d25bf5f0595bbe24655141438e7a100b";
        unsigned char rp[32], rs[64];
        unhex_str(rfc_pub_hex, rp, 32);
        unhex_str(rfc_sig_hex, rs, 64);
        int ok = ed25519_verify(rs, (const unsigned char *)"", 0, rp);
        printf("%s RFC 8032 TEST 1 (C ed25519_verify)\n", ok == 1 ? "PASS" : "FAIL");
        if (ok != 1) failures++;
    }

    /* --- 2. real release manifest: signature verifies --- */
    {
        unhex_str(SIGNATURE_HEX, sig, 64);
        unhex_str(PUBKEY_HEX, pubfile, 32);
        /* the fixture pub must equal the baked-in build pubkey */
        if (memcmp(pubfile, QZ_OTA_PUBKEY, 32) != 0) {
            printf("FAIL fixture pubkey != build pubkey (ota_pubkey.h drift?)\n");
            failures++;
        }
        size_t plen = strlen(SIGNED_PAYLOAD) / 2;
        unhex_str(SIGNED_PAYLOAD, payload, sizeof(payload));
        int ok = ed25519_verify(sig, payload, plen, QZ_OTA_PUBKEY);
        printf("%s release manifest v1 signature (C verify, %zu-byte payload)\n",
               ok == 1 ? "PASS" : "FAIL", plen);
        if (ok != 1) failures++;

        /* tampered payload must fail */
        payload[0] ^= 0x01;
        int bad = ed25519_verify(sig, payload, plen, QZ_OTA_PUBKEY);
        printf("%s tampered payload rejected\n", bad == 0 ? "PASS" : "FAIL");
        if (bad != 0) failures++;
        payload[0] ^= 0x01;
    }

    /* --- 3. wire-form reconstruction (what quartz_ota.c does) --- */
    {
        size_t wlen = strlen(WIRE_MANIFEST) / 2;
        unhex_str(WIRE_MANIFEST, wire_payload, sizeof(wire_payload) - 2);
        wire_payload[wlen] = '\0';
        size_t rlen = 0;
        if (reconstruct_payload((const char *)wire_payload,
                                payload, sizeof(payload), &rlen) != 0) {
            printf("FAIL wire reconstruction\n");
            failures++;
        } else {
            /* reconstructed payload == embedded signed payload */
            size_t slen = strlen(SIGNED_PAYLOAD) / 2;
            unsigned char ref[1024];
            unhex_str(SIGNED_PAYLOAD, ref, sizeof(ref));
            if (rlen != slen || memcmp(payload, ref, rlen) != 0) {
                printf("FAIL reconstructed payload != signed payload\n");
                failures++;
            } else {
                printf("PASS wire reconstruction byte-identical (%zu bytes)\n", rlen);
            }
            int ok = ed25519_verify(sig, payload, rlen, QZ_OTA_PUBKEY);
            printf("%s signature over reconstructed payload\n",
                   ok == 1 ? "PASS" : "FAIL");
            if (ok != 1) failures++;
        }
    }

    if (failures) { printf("%d FAILURE(S)\n", failures); return 1; }
    printf("ALL OTA HOST TESTS PASS\n");
    return 0;
}
