/**
 * quartz_puf.c — SRAM PUF Identity with Fuzzy Commitment (v2)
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
 * WHY v1 FAILED (keep this receipt): v1 hashed ONE capture five times with
 * different round-tags and treated hash-bit agreement as "stability" — the
 * agreement rate measured was exactly the 6.25% chance level for 5-way
 * hashing, so the enrolled key was ~17 chance bits plus zeros, and every
 * cold boot failed reconstruction and re-enrolled a new identity.
 *
 * SECURITY:
 *   - K never leaves SRAM, never crosses the wire. The submit payload
 *     carries only per-block responses SHA256(header ‖ attest_key ‖ nonce ‖ salt),
 *     unforgeable without K.
 *   - Helper data (stored in flash) does not reveal K or P.
 *   - Warm boots reconstruct trivially: the capture region retains the
 *     previous power-on pattern (nothing in the firmware writes it), so
 *     noise ≈ 0. No DEV mode needed.
 */

#include "quartz_puf.h"
#include <string.h>
#include <stdio.h>

#ifdef ESP_PLATFORM
#include "esp_log.h"
#include "esp_system.h"
#include "esp_mac.h"
#include "esp_random.h"
#include "nvs_flash.h"
#include "nvs.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "mbedtls/sha256.h"
#include "soc/rtc.h"

static const char *TAG = "QZ.PUF";
#endif

/* NVS namespace for PUF */
#define PUF_NVS_NS "qz_puf"
#define PUF_KEY_HELPER "helper"

/* === THE KEY TRICK: RTC NOINIT buffer ===
 *
 * RTC_NOINIT_ATTR places this in .rtc_noinit section in RTC memory.
 * The bootloader and CRT startup code DO NOT touch this section.
 * On power-on reset, it contains raw undefined SRAM values = PUF.
 *
 * Layout note: keep these declarations byte-identical across firmware
 * versions — the identity is bound to the SRAM cells at these addresses.
 */

#define PUF_CAPTURE_SIZE  512   /* Raw bytes from RTC SRAM */
#define PUF_COLD_MAGIC    0xDEADBEEFCAFEBABEULL

#ifdef ESP_PLATFORM
RTC_NOINIT_ATTR volatile uint8_t  g_puf_capture[PUF_CAPTURE_SIZE];
RTC_NOINIT_ATTR volatile uint64_t g_puf_cold_marker;
RTC_NOINIT_ATTR volatile uint32_t g_puf_capture_valid;
#else
volatile uint8_t  g_puf_capture[PUF_CAPTURE_SIZE];
volatile uint64_t g_puf_cold_marker;
volatile uint32_t g_puf_capture_valid;
#endif

/* === Internal state === */
static uint8_t s_id_key[QZ_PUF_ID_BYTES] = {0};    /* identity key — SRAM only */
static uint8_t s_puf_key[QZ_PUF_KEY_SIZE] = {0};   /* attestation key — SRAM only */
static qz_puf_state_t s_puf_state = QZ_PUF_UNENROLLED;
static char s_fingerprint[17] = {0};
static qz_puf_helper_t s_helper;

/* === SHA-256 helper === */
static void sha256_hash(const uint8_t *data, int len, uint8_t *out) {
#ifdef ESP_PLATFORM
    mbedtls_sha256_context ctx;
    mbedtls_sha256_init(&ctx);
    mbedtls_sha256_starts(&ctx, 0);
    mbedtls_sha256_update(&ctx, data, len);
    mbedtls_sha256_finish(&ctx, out);
    mbedtls_sha256_free(&ctx);
#else
    memset(out, 0, 32);
#endif
}

/* === Read the RTC NOINIT capture region ===
 *
 * Read on EVERY boot:
 *   Cold boot: genuine power-on SRAM state (the PUF).
 *   Warm boot: the same cells retaining the previous pattern — nothing in
 *   the firmware writes this region, so the sketch reconstructs identically.
 *
 * NEVER write to this region — any write would permanently perturb the
 * physical pattern until the next power cycle.
 */
static void read_puf_capture(uint8_t *buf, int len) {
#ifdef ESP_PLATFORM
    esp_reset_reason_t reason = esp_reset_reason();
    int copy_len = len < PUF_CAPTURE_SIZE ? len : PUF_CAPTURE_SIZE;
    for (int i = 0; i < copy_len; i++) {
        buf[i] = g_puf_capture[i];
    }
    if (len > copy_len) {
        uint8_t hash_ext[32];
        sha256_hash((uint8_t *)g_puf_capture, PUF_CAPTURE_SIZE, hash_ext);
        for (int i = copy_len; i < len; i++) {
            buf[i] = hash_ext[i % 32];
        }
    }

    ESP_LOGI(TAG, "SRAM capture (%d bytes, %s boot): %02x %02x %02x %02x %02x %02x %02x %02x ...",
             PUF_CAPTURE_SIZE,
             reason == ESP_RST_POWERON ? "cold" : "warm",
             buf[0], buf[1], buf[2], buf[3],
             buf[4], buf[5], buf[6], buf[7]);
#else
    memset(buf, 0xAA, len);
#endif
}

/* === Mix PUF sample with chip-specific data ===
 *
 * The RTC SRAM pattern provides the physical per-chip component; mixing in
 * the MAC binds the sketch to this specific chip (a helper blob transplanted
 * to another chip decodes to garbage and fails closed).
 */
static void mix_puf_with_chip(uint8_t *buf, int len) {
#ifdef ESP_PLATFORM
    uint8_t mac[6];
    esp_read_mac(mac, ESP_MAC_BASE);

    /* XOR MAC into buffer with position-dependent mixing */
    for (int i = 0; i < len; i++) {
        buf[i] ^= mac[i % 6];
        buf[i] ^= (mac[0] * (i + 1) + mac[1] * (i + 7) + mac[2] * (i + 13)) & 0xFF;
    }
#endif
}

/* === NVS persistence === */

static bool load_helper_data(qz_puf_helper_t *h) {
#ifdef ESP_PLATFORM
    nvs_handle_t handle;
    if (nvs_open(PUF_NVS_NS, NVS_READONLY, &handle) != ESP_OK) return false;

    size_t needed = sizeof(*h);
    esp_err_t err = nvs_get_blob(handle, PUF_KEY_HELPER, h, &needed);
    nvs_close(handle);

    /* v2 format only — a v1 blob (different size) is stale: re-enroll */
    return (err == ESP_OK && needed == sizeof(*h)
            && h->version == QZ_PUF_HELPER_VERSION
            && h->rep_factor == QZ_PUF_REP_FACTOR);
#else
    return false;
#endif
}

static bool save_helper_data(const qz_puf_helper_t *h) {
#ifdef ESP_PLATFORM
    nvs_handle_t handle;
    if (nvs_open(PUF_NVS_NS, NVS_READWRITE, &handle) != ESP_OK) return false;

    esp_err_t err = nvs_set_blob(handle, PUF_KEY_HELPER, h, sizeof(*h));
    nvs_commit(handle);
    nvs_close(handle);

    return (err == ESP_OK);
#else
    return false;
#endif
}

/* === Repetition encode: identity bit b → 32 codeword bits ===
 *
 * Codeword bit p encodes identity bit (p / QZ_PUF_REP_FACTOR).
 * 128 bits × 32 repetitions = 4096 bits = 512 bytes.
 */
static void rep_encode(const uint8_t id_key[QZ_PUF_ID_BYTES],
                       uint8_t codeword[QZ_PUF_HELPER_SIZE]) {
    memset(codeword, 0, QZ_PUF_HELPER_SIZE);
    for (int b = 0; b < QZ_PUF_ID_BYTES * 8; b++) {
        if ((id_key[b / 8] >> (b % 8)) & 1) {
            for (int j = 0; j < QZ_PUF_REP_FACTOR; j++) {
                int p = b * QZ_PUF_REP_FACTOR + j;
                codeword[p >> 3] |= (uint8_t)(1 << (p & 7));
            }
        }
    }
}

static int hamming(const uint8_t *a, const uint8_t *b, int len) {
    int d = 0;
    for (int i = 0; i < len; i++) {
        uint8_t x = (uint8_t)(a[i] ^ b[i]);
        while (x) { d += (x & 1); x >>= 1; }
    }
    return d;
}

/* === The 32-byte mining-attestation key, derived from the identity key.
 * Lives only in SRAM; never stored, never transmitted. === */
static void derive_attest_key(const uint8_t id_key[QZ_PUF_ID_BYTES],
                              uint8_t out[QZ_PUF_KEY_SIZE]) {
    uint8_t buf[QZ_PUF_ID_BYTES + 20];
    memcpy(buf, id_key, QZ_PUF_ID_BYTES);
    memcpy(buf + QZ_PUF_ID_BYTES, "quartz-puf-attest-v2", 20);
    sha256_hash(buf, sizeof(buf), out);
}

static void set_fingerprint(const uint8_t id_key[QZ_PUF_ID_BYTES]) {
    uint8_t fp_hash[QZ_PUF_KEY_SIZE];
    sha256_hash(id_key, QZ_PUF_ID_BYTES, fp_hash);
    for (int i = 0; i < 8; i++) {
        sprintf(s_fingerprint + i * 2, "%02x", fp_hash[i]);
    }
    s_fingerprint[16] = '\0';
}

/* === Enrollment (first boot, or after an explicit 'puf reenroll') === */
static int enroll_puf(const uint8_t *raw /*512B, MAC-mixed*/) {
#ifdef ESP_PLATFORM
    ESP_LOGI(TAG, "Enrolling SRAM PUF identity (fuzzy commitment v2)...");

    /* Identity key: 128-bit from hardware RNG, mixed with this boot's
     * capture (the radio may not be warm this early — the capture adds
     * physical entropy). */
    uint8_t id_key[QZ_PUF_ID_BYTES];
    esp_fill_random(id_key, sizeof(id_key));
    for (int i = 0; i < QZ_PUF_ID_BYTES; i++) {
        id_key[i] ^= raw[i * 2];
    }

    /* Code-offset sketch: helper = rep(id_key) XOR capture */
    uint8_t codeword[QZ_PUF_HELPER_SIZE];
    rep_encode(id_key, codeword);

    memset(&s_helper, 0, sizeof(s_helper));
    s_helper.version = QZ_PUF_HELPER_VERSION;
    s_helper.rep_factor = QZ_PUF_REP_FACTOR;
    esp_fill_random(s_helper.challenge_salt, QZ_PUF_SALT_SIZE);
    sha256_hash(id_key, QZ_PUF_ID_BYTES, s_helper.key_hash);
    for (int i = 0; i < QZ_PUF_HELPER_SIZE; i++) {
        s_helper.helper_data[i] = raw[i] ^ codeword[i];
    }

    if (!save_helper_data(&s_helper)) {
        ESP_LOGE(TAG, "Failed to save PUF helper data to NVS");
        return -1;
    }

    memcpy(s_id_key, id_key, QZ_PUF_ID_BYTES);
    derive_attest_key(id_key, s_puf_key);
    set_fingerprint(id_key);
    ESP_LOGI(TAG, "PUF enrolled! Fingerprint: %s", s_fingerprint);
    s_puf_state = QZ_PUF_ENROLLED;
    return 0;
#else
    return -1;
#endif
}

/* === Reconstruction (every boot with valid v2 helper data) === */
static int reconstruct_puf(const uint8_t *raw /*512B, MAC-mixed*/) {
    /* C' = capture ⊕ helper = rep(K) ⊕ (P' ⊕ P) */
    uint8_t cprime[QZ_PUF_HELPER_SIZE];
    for (int i = 0; i < QZ_PUF_HELPER_SIZE; i++) {
        cprime[i] = raw[i] ^ s_helper.helper_data[i];
    }

    /* Majority-decode: identity bit b = majority over its 32 repetitions.
     * A single flipped SRAM bit flips exactly one repetition of one key
     * bit — majority tolerates up to 15 flipped repetitions per group. */
    uint8_t id_key[QZ_PUF_ID_BYTES];
    memset(id_key, 0, sizeof(id_key));
    for (int b = 0; b < QZ_PUF_ID_BYTES * 8; b++) {
        int ones = 0;
        for (int j = 0; j < QZ_PUF_REP_FACTOR; j++) {
            int p = b * QZ_PUF_REP_FACTOR + j;
            ones += (cprime[p >> 3] >> (p & 7)) & 1;
        }
        if (ones > (QZ_PUF_REP_FACTOR / 2)) {
            id_key[b / 8] |= (uint8_t)(1 << (b % 8));
        }
    }

    /* Verify against the stored hash — FAIL-CLOSED on mismatch */
    uint8_t check[QZ_PUF_KEY_SIZE];
    sha256_hash(id_key, QZ_PUF_ID_BYTES, check);
    if (memcmp(check, s_helper.key_hash, QZ_PUF_KEY_SIZE) != 0) {
        ESP_LOGE(TAG, "PUF reconstruction FAILED — identity HELD, not re-enrolling.");
        ESP_LOGE(TAG, "SRAM pattern drifted beyond the repetition code's tolerance.");
        ESP_LOGE(TAG, "Attestations disabled this session. Manual reset: 'puf reenroll'");
        return -1;
    }

    /* Measure the real inter-boot SRAM noise (drives rep-factor tuning) */
    uint8_t codeword[QZ_PUF_HELPER_SIZE];
    rep_encode(id_key, codeword);
    int flips = hamming(cprime, codeword, QZ_PUF_HELPER_SIZE);
    ESP_LOGI(TAG, "PUF noise vs enrollment: %d / %d bits (%.2f%%)",
             flips, QZ_PUF_HELPER_SIZE * 8,
             (float)flips / (QZ_PUF_HELPER_SIZE * 8) * 100.0f);

    memcpy(s_id_key, id_key, QZ_PUF_ID_BYTES);
    derive_attest_key(id_key, s_puf_key);
    set_fingerprint(id_key);
    ESP_LOGI(TAG, "PUF ready! Fingerprint: %s", s_fingerprint);
    s_puf_state = QZ_PUF_ENROLLED;
    return 0;
}

/* === Public API === */

int quartz_puf_init(void) {
#ifdef ESP_PLATFORM
    ESP_LOGI(TAG, "Initializing SRAM PUF (fuzzy commitment v2)...");

    /* Load helper if present (v2 format only — a v1 blob is stale) */
    memset(&s_helper, 0, sizeof(s_helper));
    bool has_helper = load_helper_data(&s_helper);

    /* Read the capture region on EVERY boot — this must run before anything
     * else in app_main can touch the RTC NOINIT region. */
    uint8_t raw[PUF_CAPTURE_SIZE];
    read_puf_capture(raw, PUF_CAPTURE_SIZE);
    mix_puf_with_chip(raw, PUF_CAPTURE_SIZE);

    if (!has_helper) {
        ESP_LOGI(TAG, "No v2 enrollment — binding a fresh identity to this chip");
        return enroll_puf(raw);
    }
    if (reconstruct_puf(raw) == 0) {
        return 0;
    }

    /* FAIL-CLOSED: the identity is held (helper untouched), no re-enroll.
     * Mining continues with attestations off; the failure is logged. */
    snprintf(s_fingerprint, sizeof(s_fingerprint), "drifted");
    s_puf_state = QZ_PUF_DRIFTED;
    return 0;
#else
    memset(s_puf_key, 0xAA, QZ_PUF_KEY_SIZE);
    s_puf_state = QZ_PUF_ENROLLED;
    return 0;
#endif
}

/* === Manual credential re-issue (serial 'puf reenroll') ===
 * Erases the sketch; the NEXT boot enrolls a fresh random identity key
 * bound to this chip's SRAM pattern. The chip binding survives; the
 * fingerprint changes (new random key) — a re-credential event for the
 * P2 registry's provenance chain. */
int quartz_puf_force_reenroll(void) {
#ifdef ESP_PLATFORM
    nvs_handle_t handle;
    if (nvs_open(PUF_NVS_NS, NVS_READWRITE, &handle) != ESP_OK) return -1;
    nvs_erase_key(handle, PUF_KEY_HELPER);
    nvs_commit(handle);
    nvs_close(handle);
    memset(&s_helper, 0, sizeof(s_helper));
    s_puf_state = QZ_PUF_UNENROLLED;
    ESP_LOGW(TAG, "PUF sketch erased — rebooting to enroll a fresh credential.");
    return 0;
#else
    return -1;
#endif
}

const uint8_t *quartz_puf_get_key(void) {
    if (s_puf_state != QZ_PUF_ENROLLED) return NULL;
    return s_puf_key;
}

void quartz_puf_mining_response(
    const uint8_t *header,
    uint64_t nonce,
    uint8_t response[32]
) {
#ifdef ESP_PLATFORM
    memset(response, 0, 32);
    if (s_puf_state != QZ_PUF_ENROLLED) return;   /* attestations off */

    mbedtls_sha256_context ctx;
    mbedtls_sha256_init(&ctx);
    mbedtls_sha256_starts(&ctx, 0);

    if (header) {
        mbedtls_sha256_update(&ctx, header, 80);
    }
    mbedtls_sha256_update(&ctx, s_puf_key, QZ_PUF_KEY_SIZE);
    mbedtls_sha256_update(&ctx, (uint8_t *)&nonce, sizeof(nonce));
    mbedtls_sha256_update(&ctx, s_helper.challenge_salt, QZ_PUF_SALT_SIZE);

    mbedtls_sha256_finish(&ctx, response);
    mbedtls_sha256_free(&ctx);
#else
    memset(response, 0, 32);
#endif
}

qz_puf_state_t quartz_puf_get_state(void) {
    return s_puf_state;
}

const char *quartz_puf_get_fingerprint(void) {
    return s_fingerprint[0] ? s_fingerprint : "unenrolled";
}
