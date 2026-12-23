/**
 * quartz_ota.c — Signed-manifest OTA updates (2026-12-13, P2)
 *
 * Flow (see quartz_ota.h):
 *   boot check → every 20th successful work poll → fetch manifest →
 *   verify Ed25519 signature + ota_version floor → stream bin into the
 *   inactive ota slot while hashing (sha256) → commit, set boot slot,
 *   reboot → new firmware confirms itself after 5 consecutive successful
 *   work polls (esp_ota_mark_app_valid_cancel_rollback) and raises the
 *   NVS floor. Anything short of that = bootloader rollback on reboot.
 *
 * All HTTP here is plain HTTP on the SAME node the board already mines
 * with (relative paths, host:port from quartz_wifi) — signature and
 * sha256 provide integrity, so no TLS dependency (LAN farms stay
 * airgap-safe). Requires Content-Length responses (both the node and
 * nginx-fronted seeds send it; chunked responses are refused).
 */

#include "quartz_ota.h"
#include "quartz_wifi.h"
#include "quartz.h"

#ifdef ESP_PLATFORM

#include <string.h>
#include <stdio.h>
#include <stdlib.h>

#include "esp_log.h"
#include "esp_system.h"
#include "esp_http_client.h"
#include <fcntl.h>
#include <sys/select.h>
#include <errno.h>
#include "esp_ota_ops.h"
#include "esp_partition.h"
#include "esp_app_format.h"
#include "mbedtls/sha256.h"
#include "nvs.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "lwip/sockets.h"
#include "lwip/netdb.h"
#include "lwip/inet.h"

#include "ota_pubkey.h"          /* generated: QZ_OTA_PUBKEY[32] */
#include "ed25519-lib/ed25519.h" /* existing firmware Ed25519 — no new deps */

static const char *TAG = "QZ.OTA";

/* Chip key inside the manifest's "bins" object.
 * Set per firmware dir in main/CMakeLists.txt:
 *   classic → QZ_OTA_CHIP_KEY="classic"   C3 → QZ_OTA_CHIP_KEY="c3" */
#ifndef QZ_OTA_CHIP_KEY
#define QZ_OTA_CHIP_KEY "c3"
#endif

/* Tunables */
#define OTA_MANIFEST_PATH   "/api/v1/ota/manifest"
#define OTA_BIN_PATH_PREFIX "/api/v1/ota/bins/"
#define OTA_IPFS_GW_HOST   "ipfs.quartzchain.net"  /* v24: gateway-first bins fetch */
#define OTA_IPFS_GW_PORT   80
/* v28: release stamp folded into FW_VERSION_STRING ("v089.42-ota28") — ota-release.py verifies the combined string in every bin */
#define OTA_POLLS_BETWEEN_CHECKS   20   /* work polls (~28s each) */
#define OTA_RECHECK_INTERVAL_S     30   /* v15: time-based floor on re-checks */
#define OTA_BOOT_CHECK_TIMEOUT_S   120  /* wait this long for WiFi on boot */
#define OTA_CONFIRM_POLLS          5    /* consecutive work polls to confirm */
#define OTA_CONFIRM_MINING_CYCLES  10   /* v22 fallback: ~5 min of live hash progress */
#define OTA_MANIFEST_MAX           2048
#define OTA_HTTP_TIMEOUT_S         10
#define OTA_CONNECT_TIMEOUT_S      8    /* v17: bounded non-blocking connect */
#define OTA_BIN_TIMEOUT_S          60
#define OTA_CHUNK                  4096

/* NVS layout (namespace "qz_ota") */
#define OTA_NVS_NS     "qz_ota"
#define OTA_NVS_FLOOR  "floor"     /* u32: highest self-confirmed ota_version */
#define OTA_NVS_PEND   "pend"      /* u8:  booting a pending-verify image   */
#define OTA_NVS_PENDV  "pend_ver"  /* u32: ota_version of pending image     */

/* State */
static volatile uint32_t s_work_polls = 0;      /* successful fetch count */
static volatile uint8_t  s_confirm_streak = 0;  /* consecutive successes  */
static uint32_t s_last_hash_count = 0;          /* v22: mining-health fallback trackers */
static uint8_t  s_mining_ok_cycles = 0;
extern volatile uint32_t g_hash_count;
static char             s_dns_host[64] = {0};   /* last-good OTA DNS cache */
static uint32_t         s_dns_ip   = 0;
static bool             s_dns_valid = false;
static volatile bool     s_task_started = false;
static volatile bool     s_force_check  = false;   /* manual update command */
static volatile bool     s_ota_in_progress = false;

/* ------------------------------------------------------------------ */
/* Mining hooks (called from the WiFi/HTTP task context)               */
/* ------------------------------------------------------------------ */

void quartz_ota_note_work_poll(void) {
    s_work_polls++;
    if (s_confirm_streak < 200) s_confirm_streak++;
}

void quartz_ota_note_poll_failed(void) {
    s_confirm_streak = 0;
}

/* ------------------------------------------------------------------ */
/* Minimal JSON field extraction (manifest is canonical, ~700 bytes)   */
/* ------------------------------------------------------------------ */

static bool json_find_string(const char *json, const char *key,
                             char *out, size_t out_len) {
    char pattern[48];
    snprintf(pattern, sizeof(pattern), "\"%s\"", key);
    const char *p = strstr(json, pattern);
    if (!p) return false;
    p += strlen(pattern);
    while (*p == ':' || *p == ' ' || *p == '\t') p++;
    if (*p != '"') return false;
    p++;
    const char *end = strchr(p, '"');
    if (!end) return false;
    size_t len = (size_t)(end - p);
    if (len >= out_len) return false;
    memcpy(out, p, len);
    out[len] = '\0';
    return true;
}

static bool json_find_uint(const char *json, const char *key,
                           uint32_t *out) {
    char pattern[48];
    snprintf(pattern, sizeof(pattern), "\"%s\"", key);
    const char *p = strstr(json, pattern);
    if (!p) return false;
    p += strlen(pattern);
    while (*p == ':' || *p == ' ' || *p == '\t') p++;
    if (*p < '0' || *p > '9') return false;
    *out = (uint32_t)strtoul(p, NULL, 10);
    return true;
}

/* Hex → bytes (lowercase; producer writes lowercase hex) */
static bool hex_to_bytes(const char *hex, uint8_t *out, size_t out_len) {
    if (strlen(hex) != out_len * 2) return false;
    for (size_t i = 0; i < out_len; i++) {
        uint8_t hi = 0, lo = 0;
        char c = hex[i * 2];
        if (c >= '0' && c <= '9') hi = c - '0';
        else if (c >= 'a' && c <= 'f') hi = c - 'a' + 10;
        else return false;
        c = hex[i * 2 + 1];
        if (c >= '0' && c <= '9') lo = c - '0';
        else if (c >= 'a' && c <= 'f') lo = c - 'a' + 10;
        else return false;
        out[i] = (hi << 4) | lo;
    }
    return true;
}

/* ------------------------------------------------------------------ */
/* Raw-socket HTTP client (same style as quartz_wifi.c http_request,   */
/* but streaming-capable — a 1.6MB bin must never be buffered whole)   */
/* ------------------------------------------------------------------ */

static int ota_connect(const char *host, int port, const char *path) {

    /* 2026-12-20: DNS on home networks is flaky (observed live — boards
     * mine fine but OTA's per-request gethostbyname intermittently fails,
     * stalling every OTA check). Try resolution up to 3x, then fall back
     * to the last-known-good address for this host. */
    struct in_addr resolved = {0};
    bool have_addr = false;
    struct hostent *he = NULL;
    for (int _dns_try = 0; _dns_try < 3 && !he; _dns_try++) {
        he = gethostbyname(host);
        if (!he) vTaskDelay(pdMS_TO_TICKS(1000));
    }
    if (he && he->h_addr_list[0]) {
        resolved = *((struct in_addr *)he->h_addr_list[0]);
        snprintf(s_dns_host, sizeof(s_dns_host), "%s", host);
        s_dns_ip = resolved.s_addr;
        s_dns_valid = true;
        have_addr = true;
    } else if (s_dns_valid && strcmp(s_dns_host, host) == 0) {
        ESP_LOGW(TAG, "DNS failed for %s — using last-known address", host);
        resolved.s_addr = s_dns_ip;
        have_addr = true;
    }
    if (!have_addr) {
        ESP_LOGW(TAG, "DNS failed for %s", host);
        return -1;
    }

    int sock = socket(AF_INET, SOCK_STREAM, 0);
    if (sock < 0) {
        ESP_LOGW(TAG, "connect: socket() failed errno=%d", errno);
        return -1;
    }

    struct timeval tv = {.tv_sec = OTA_HTTP_TIMEOUT_S, .tv_usec = 0};
    setsockopt(sock, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
    setsockopt(sock, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));

    struct sockaddr_in addr = {0};
    addr.sin_family = AF_INET;
    addr.sin_port = htons((uint16_t)port);
    addr.sin_addr = resolved;

    /* v17: a blocking connect() has NO lwip timeout — when the node is busy
     * accepting another client, connect() can wedge indefinitely, and
     * s_ota_in_progress then locks the whole OTA task out forever (the
     * "silent task" of 2026-12-21). Non-blocking connect + bounded select()
     * guarantees the fetch always returns. */
    int _fl = fcntl(sock, F_GETFL, 0);
    fcntl(sock, F_SETFL, _fl | O_NONBLOCK);
    int _rc = connect(sock, (struct sockaddr *)&addr, sizeof(addr));
    if (_rc < 0 && errno != EINPROGRESS) {
        ESP_LOGW(TAG, "connect: %s:%d failed errno=%d (%s)", host, port,
                 errno, strerror(errno));
        close(sock);
        return -1;
    }
    if (_rc < 0) {
        fd_set _wset;
        FD_ZERO(&_wset);
        FD_SET(sock, &_wset);
        struct timeval _ctv = {.tv_sec = OTA_CONNECT_TIMEOUT_S, .tv_usec = 0};
        if (select(sock + 1, NULL, &_wset, NULL, &_ctv) <= 0) {
            ESP_LOGW(TAG, "connect: %s:%d timed out after %ds", host, port,
                     OTA_CONNECT_TIMEOUT_S);
            close(sock);
            return -1;
        }
        int _soerr = 0;
        socklen_t _solen = sizeof(_soerr);
        getsockopt(sock, SOL_SOCKET, SO_ERROR, &_soerr, &_solen);
        if (_soerr != 0) {
            ESP_LOGW(TAG, "connect: %s:%d failed errno=%d (%s)", host, port,
                     _soerr, strerror(_soerr));
            close(sock);
            return -1;
        }
    }
    fcntl(sock, F_SETFL, _fl);   /* restore blocking for send/recv timeouts */

    char req[512];
    int req_len = snprintf(req, sizeof(req),
        "GET %s HTTP/1.1\r\nHost: %s\r\nConnection: close\r\n\r\n",
        path, host);
    if (req_len <= 0 || send(sock, req, req_len, 0) != req_len) {
        ESP_LOGW(TAG, "send to %s:%d failed errno=%d (%s)", host, port,
                 errno, strerror(errno));
        close(sock);
        return -1;
    }
    return sock;
}

/* Read + parse response headers. Returns 0 on HTTP 200 with a
 * Content-Length, -1 otherwise (any other status, missing length,
 * chunked, or connection failure). */
static int ota_read_headers(int sock, int *status, long *content_len) {
    char hdr[1024];
    size_t used = 0;
    while (used < sizeof(hdr) - 1) {
        char c;
        int n = recv(sock, &c, 1, 0);
        if (n <= 0) return -1;
        hdr[used++] = c;
        /* end of headers */
        if (used >= 4 && memcmp(hdr + used - 4, "\r\n\r\n", 4) == 0) break;
        /* header block unreasonably large → not our node's format */
        if (c == '\n' && used > 2 && hdr[used - 2] == '\n') break;
    }
    hdr[used] = '\0';

    if (strncmp(hdr, "HTTP/1.", 7) != 0) return -1;
    /* "HTTP/1.x 200" */
    const char *sp = strchr(hdr, ' ');
    if (!sp) return -1;
    *status = atoi(sp + 1);
    if (*status != 200) return -1;

    /* case-insensitive Content-Length lookup (newlib lacks strcasestr) */
    char *cl = NULL;
    for (char *p = hdr; *p; p++) {
        if ((p[0] | 0x20) == 'c' && strncasecmp(p, "content-length:", 15) == 0) {
            cl = p;
            break;
        }
    }
    if (!cl) return -1;   /* chunked / missing length → refuse */
    *content_len = strtol(cl + 15, NULL, 10);
    if (*content_len <= 0) return -1;
    return 0;
}

/* ------------------------------------------------------------------ */
/* Manifest fetch + verify                                             */
/* ------------------------------------------------------------------ */

struct ota_manifest {
    uint32_t ota_version;
    char     file[80];
    char     cid[80];      /* v24: IPFS CID — gateway-first bins fetch */
    char     sha256_hex[65];
    uint32_t size;
};

/* Signed payload = the canonical manifest JSON minus the "signature"
 * field. The producer emits canonical sorted-keys compact JSON with
 * "signature" LAST, so the wire form reads:
 *   {"bins":…,"ota_version":N,"released_at":"…","signature":"…"}
 * The signed payload is that object WITHOUT the signature member — i.e.
 * everything up to the comma before "signature", plus the root closing
 * brace the comma replaced. Two string ops, no JSON re-serialization. */
static const char *ota_signature_split(const char *manifest,
                                       size_t *payload_len) {
    const char *sig_key = strstr(manifest, "\"signature\"");
    if (!sig_key) return NULL;
    /* walk back over the ',' before "signature" (canonical compact form) */
    if (sig_key <= manifest || sig_key[-1] != ',') return NULL;
    *payload_len = (size_t)(sig_key - manifest - 1);
    const char *colon = sig_key + strlen("\"signature\"");
    while (*colon == ':' || *colon == ' ') colon++;
    if (*colon != '"') return NULL;
    const char *sig_start = colon + 1;
    const char *sig_end = strchr(sig_start, '"');
    if (!sig_end || (size_t)(sig_end - sig_start) != 128) return NULL;
    return sig_start;
}

static bool ota_fetch_manifest(struct ota_manifest *m,
                               char *payload_buf, size_t payload_cap,
                               size_t *payload_len) {
    char resp[OTA_MANIFEST_MAX];
    memset(resp, 0, sizeof(resp));

    int sock = ota_connect(quartz_wifi_node_host(), quartz_wifi_node_port(),
                           OTA_MANIFEST_PATH);
    if (sock < 0) {
        ESP_LOGW(TAG, "manifest: connect failed");
        return false;
    }

    int status = 0;
    long clen = 0;
    if (ota_read_headers(sock, &status, &clen) != 0 || clen >= (long)sizeof(resp)) {
        ESP_LOGW(TAG, "manifest: bad HTTP response (status=%d len=%ld)", status, clen);
        close(sock);
        return false;
    }

    long total = 0;
    while (total < clen) {
        int n = recv(sock, resp + total, (size_t)(clen - total), 0);
        if (n <= 0) break;
        total += n;
    }
    close(sock);
    resp[total] = '\0';
    if (total != clen) {
        ESP_LOGW(TAG, "manifest: short read (%ld/%ld)", total, clen);
        return false;
    }

    /* Parse the fields this chip cares about */
    if (!json_find_uint(resp, "ota_version", &m->ota_version)) {
        ESP_LOGW(TAG, "manifest: no ota_version");
        return false;
    }

    /* Locate the bins.<chip> object, then file/sha256/size inside it.
     * Canonical form: "bins":{"c3":{...},"classic":{...}} — find the
     * chip key and take its {...} span. */
    char chip_pat[24];
    snprintf(chip_pat, sizeof(chip_pat), "\"%s\":{", QZ_OTA_CHIP_KEY);
    const char *chip = strstr(resp, chip_pat);
    if (!chip) {
        ESP_LOGW(TAG, "manifest: no '%s' entry", QZ_OTA_CHIP_KEY);
        return false;
    }
    const char *obj = chip + strlen(chip_pat) - 1;   /* at '{' */
    const char *obj_end = strchr(obj, '}');
    if (!obj_end) return false;

    char span[512];
    size_t span_len = (size_t)(obj_end - obj + 1);
    if (span_len >= sizeof(span)) return false;
    memcpy(span, obj, span_len);
    span[span_len] = '\0';

    m->cid[0] = '\0';
    json_find_string(span, "cid", m->cid, sizeof(m->cid));   /* v24: optional */
    if (!json_find_string(span, "file", m->file, sizeof(m->file)) ||
        !json_find_string(span, "sha256", m->sha256_hex, sizeof(m->sha256_hex)) ||
        !json_find_uint(span, "size", &m->size)) {
        ESP_LOGW(TAG, "manifest: incomplete %s bin entry", QZ_OTA_CHIP_KEY);
        return false;
    }

    /* Extract signed payload + signature.
     * payload = wire[:comma_before_signature] + '}'  (see
     * ota_signature_split — the comma replaced the root closing brace). */
    size_t plen = 0;
    const char *sig_hex = ota_signature_split(resp, &plen);
    if (!sig_hex) {
        ESP_LOGW(TAG, "manifest: malformed signature field");
        return false;
    }
    if (plen + 2 > payload_cap) {
        ESP_LOGW(TAG, "manifest: payload too large (%u)", (unsigned)plen);
        return false;
    }
    memcpy(payload_buf, resp, plen);
    payload_buf[plen++] = '}';   /* restore the root brace */
    payload_buf[plen] = '\0';
    *payload_len = plen;

    uint8_t sig[64];
    /* v20 ROOT-CAUSE FIX (2026-12-22, Pi agent 514f3d9): ota_signature_split
     * returns a pointer INTO the response buffer. strlen() from that point
     * counts the 128 hex chars PLUS the closing quote PLUS the root brace =
     * 130, so the strlen != out_len*2 check in hex_to_bytes (130 != 128)
     * ALWAYS failed and ota_fetch_manifest returned false SILENTLY — before
     * any signature verdict, before any bins GET. No miner could ever
     * complete an OTA. Bound the hex to exactly 128 chars and log failure. */
    char sig_hex_buf[129];
    memcpy(sig_hex_buf, sig_hex, 128);
    sig_hex_buf[128] = 0;
    if (!hex_to_bytes(sig_hex_buf, sig, sizeof(sig))) {
        ESP_LOGW(TAG, "manifest: signature hex decode failed");
        return false;
    }

    if (ed25519_verify(sig, (const unsigned char *)payload_buf, plen,
                       QZ_OTA_PUBKEY) != 1) {
        ESP_LOGE(TAG, "manifest: SIGNATURE INVALID — ignoring release");
        return false;
    }
    ESP_LOGI(TAG, "manifest: signature OK (v%u, %s %s)",
             (unsigned)m->ota_version, QZ_OTA_CHIP_KEY, m->file);
    return true;
}

/* ------------------------------------------------------------------ */
/* Bin download → inactive slot (stream + incremental sha256)          */
/* ------------------------------------------------------------------ */

/* v29: esp_http_client open + headers. Returns true with *client set when
 * HTTP 200; caller owns *client on success. */
static bool ota_http_open(const char *url, esp_http_client_handle_t *out_client,
                          long *clen) {
    esp_http_client_config_t cfg = {
        .url = url,
        .timeout_ms = OTA_BIN_TIMEOUT_S * 1000,
        .buffer_size = OTA_CHUNK,
        .buffer_size_tx = 1024,
    };
    esp_http_client_handle_t c = esp_http_client_init(&cfg);
    if (!c) return false;
    if (esp_http_client_open(c, 0) != ESP_OK) {
        esp_http_client_cleanup(c);
        return false;
    }
    esp_http_client_fetch_headers(c);
    int status = esp_http_client_get_status_code(c);
    *clen = (long)esp_http_client_get_content_length(c);
    if (status != 200) {
        ESP_LOGW(TAG, "bin fetch: HTTP %d", status);
        esp_http_client_cleanup(c);
        return false;
    }
    *out_client = c;
    return true;
}

static bool ota_flash_bin(const struct ota_manifest *m) {
    char url[256];
    const char *nhost = quartz_wifi_node_host();
    int nport = quartz_wifi_node_port();
    int use_gw = 0;
    if (m->cid[0]) {                       /* v24: gateway-first */
        snprintf(url, sizeof(url), "http://%s/ipfs/%s", OTA_IPFS_GW_HOST, m->cid);
        use_gw = 1;
    } else {
        snprintf(url, sizeof(url), "http://%s:%d%s%s", nhost, nport,
                 OTA_BIN_PATH_PREFIX, m->file);
    }

    const esp_partition_t *target = esp_ota_get_next_update_partition(NULL);
    if (!target) {
        ESP_LOGE(TAG, "no inactive OTA slot");
        return false;
    }
    if ((uint32_t)m->size > target->size) {
        ESP_LOGE(TAG, "bin %u bytes > slot %u bytes", (unsigned)m->size,
                 (unsigned)target->size);
        return false;
    }

    /* v29: esp_http_client streaming — replaces the hand-rolled raw-socket
     * client whose header/body split mis-parsed under TCP segmentation
     * (RSTs, stalls, corrupt payloads — 2026-12-22). Gateway first
     * (content-addressed), node fallback; incremental sha256 + esp_ota
     * streaming kept. */
    esp_http_client_handle_t client = NULL;
    long clen = 0;
    if (use_gw) {
        ESP_LOGI(TAG, "bin fetch via IPFS gateway");
        if (!ota_http_open(url, &client, &clen)) {
            ESP_LOGW(TAG, "bin fetch: gateway failed — falling back to node");
            use_gw = 0;
        }
    }
    if (!client) {
        snprintf(url, sizeof(url), "http://%s:%d%s%s", nhost, nport,
                 OTA_BIN_PATH_PREFIX, m->file);
        if (!ota_http_open(url, &client, &clen)) {
            ESP_LOGW(TAG, "bin fetch: connect failed");
            return false;
        }
    }
    if (clen != (long)m->size) {
        ESP_LOGE(TAG, "bin fetch: Content-Length %ld != manifest %u",
                 clen, (unsigned)m->size);
        esp_http_client_cleanup(client);
        return false;
    }

    ESP_LOGI(TAG, "OTA: writing %s (%ld bytes) → slot %s",
             m->file, clen, target->label);

    esp_ota_handle_t ota = 0;
    esp_err_t err = esp_ota_begin(target, (size_t)m->size, &ota);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "esp_ota_begin failed: %s", esp_err_to_name(err));
        esp_http_client_cleanup(client);
        return false;
    }

    mbedtls_sha256_context sha;
    mbedtls_sha256_init(&sha);
    if (mbedtls_sha256_starts(&sha, 0) != 0) {
        ESP_LOGE(TAG, "sha256 init failed");
        esp_ota_abort(ota);
        esp_http_client_cleanup(client);
        return false;
    }

    static uint8_t chunk[OTA_CHUNK];
    long received = 0;
    bool ok = true;
    while (received < clen) {
        int n = esp_http_client_read(client, (char *)chunk, (int)sizeof(chunk));
        if (n <= 0) {
            ESP_LOGE(TAG, "bin fetch: short body at %ld/%ld", received, clen);
            ok = false;
            break;
        }
        if (mbedtls_sha256_update(&sha, chunk, (size_t)n) != 0) {
            ESP_LOGE(TAG, "sha256 update failed");
            ok = false;
            break;
        }
        err = esp_ota_write(ota, chunk, (size_t)n);
        if (err != ESP_OK) {
            ESP_LOGE(TAG, "esp_ota_write failed: %s", esp_err_to_name(err));
            ok = false;
            break;
        }
        received += n;
    }
    esp_http_client_cleanup(client);

    if (!ok) {
        esp_ota_abort(ota);
        mbedtls_sha256_free(&sha);
        return false;
    }
    if (received != clen) {
        ESP_LOGE(TAG, "bin fetch: incomplete (%ld/%ld)", received, clen);
        esp_ota_abort(ota);
        mbedtls_sha256_free(&sha);
        return false;
    }

    uint8_t hash[32];
    if (mbedtls_sha256_finish(&sha, hash) != 0) {
        ESP_LOGE(TAG, "sha256 finish failed");
        esp_ota_abort(ota);
        mbedtls_sha256_free(&sha);
        return false;
    }
    mbedtls_sha256_free(&sha);

    char got_hex[65];
    for (int i = 0; i < 32; i++) snprintf(got_hex + i * 2, 3, "%02x", hash[i]);
    if (strcmp(got_hex, m->sha256_hex) != 0) {
        ESP_LOGE(TAG, "SHA256 MISMATCH: got %.16s… want %.16s…",
                 got_hex, m->sha256_hex);
        esp_ota_abort(ota);
        return false;
    }

    err = esp_ota_end(ota);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "esp_ota_end failed: %s", esp_err_to_name(err));
        return false;
    }

    /* Arm NVS pending state BEFORE rebooting (used by self-confirm to
     * raise the floor once the new image proves itself). */
    nvs_handle_t h;
    if (nvs_open(OTA_NVS_NS, NVS_READWRITE, &h) == ESP_OK) {
        nvs_set_u8(h, OTA_NVS_PEND, 1);
        nvs_set_u32(h, OTA_NVS_PENDV, m->ota_version);
        nvs_commit(h);
        nvs_close(h);
    } else {
        ESP_LOGW(TAG, "could not stage pending state in NVS");
    }

    err = esp_ota_set_boot_partition(target);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "set_boot_partition failed: %s", esp_err_to_name(err));
        return false;
    }

    ESP_LOGW(TAG, "OTA v%u installed — rebooting into new slot…",
             (unsigned)m->ota_version);
    vTaskDelay(pdMS_TO_TICKS(300));   /* flush the log */
    esp_restart();
    return true; /* unreachable */
}

/* ------------------------------------------------------------------ */
/* Self-confirm (running a PENDING_VERIFY image)                       */
/* ------------------------------------------------------------------ */

static void ota_try_confirm(void) {
    const esp_partition_t *running = esp_ota_get_running_partition();
    esp_ota_img_states_t state;
    if (esp_ota_get_state_partition(running, &state) != ESP_OK ||
        state != ESP_OTA_IMG_PENDING_VERIFY) {
        return;   /* already valid / flashed over USB */
    }

    /* v22: mining-health fallback. The work-poll streak never fires on some
     * boards (Qtt5: mining + landing blocks, streak stayed 0 — pending-verify
     * then blocks esp_ota_begin forever). Hash progress is ground truth:
     * 10 consecutive OTA cycles (~5 min) with hashes advancing = the image
     * is alive and earning; confirm it. */
    if (g_hash_count != s_last_hash_count) {
        s_last_hash_count = g_hash_count;
        if (s_mining_ok_cycles < OTA_CONFIRM_MINING_CYCLES) s_mining_ok_cycles++;
        if (s_mining_ok_cycles >= OTA_CONFIRM_MINING_CYCLES) {
            s_confirm_streak = OTA_CONFIRM_POLLS;   /* reuse the confirm path */
            ESP_LOGW(TAG, "mining-health fallback: hashes advancing (%d cycles)",
                     s_mining_ok_cycles);
        }
    } else {
        s_mining_ok_cycles = 0;   /* hashes frozen — image may be wedged */
    }

    if (s_confirm_streak >= OTA_CONFIRM_POLLS) {
        esp_err_t err = esp_ota_mark_app_valid_cancel_rollback();
        if (err == ESP_OK) {
            ESP_LOGW(TAG, "OTA self-confirmed after %d healthy polls",
                     OTA_CONFIRM_POLLS);
            /* raise the floor to the pending version */
            nvs_handle_t h;
            uint32_t pend_ver = 0;
            uint8_t pend = 0;
            if (nvs_open(OTA_NVS_NS, NVS_READWRITE, &h) == ESP_OK) {
                nvs_get_u8(h, OTA_NVS_PEND, &pend);
                nvs_get_u32(h, OTA_NVS_PENDV, &pend_ver);
                if (pend) {
                    nvs_set_u32(h, OTA_NVS_FLOOR, pend_ver);
                    nvs_set_u8(h, OTA_NVS_PEND, 0);
                    nvs_commit(h);
                    ESP_LOGW(TAG, "ota floor raised to v%u",
                             (unsigned)pend_ver);
                }
                nvs_close(h);
            }
        } else {
            ESP_LOGE(TAG, "mark_app_valid failed: %s", esp_err_to_name(err));
        }
    }
}

/* ------------------------------------------------------------------ */
/* The task                                                            */
/* ------------------------------------------------------------------ */

static void ota_check(void) {
    if (s_ota_in_progress) return;
    s_ota_in_progress = true;

    struct ota_manifest m = {0};
    static char payload_buf[OTA_MANIFEST_MAX];
    size_t payload_len = 0;

    /* Floor check first — refuse downgrades before any download. */
    uint32_t floor = 0;
    nvs_handle_t h;
    if (nvs_open(OTA_NVS_NS, NVS_READONLY, &h) == ESP_OK) {
        nvs_get_u32(h, OTA_NVS_FLOOR, &floor);
        nvs_close(h);
    }

    if (!ota_fetch_manifest(&m, payload_buf, sizeof(payload_buf), &payload_len)) {
        s_ota_in_progress = false;
        return;
    }
    if (m.ota_version <= floor) {
        ESP_LOGI(TAG, "no update: manifest v%u <= floor v%u",
                 (unsigned)m.ota_version, (unsigned)floor);
        s_ota_in_progress = false;
        return;
    }
    /* v25: self-version gate — the running binary KNOWS its own OTA version.
     * The floor/NVS path can't save a board whose confirm counter never
     * fires (Qtt5: polls=0 + fallback counter resets every re-flash reboot —
     * the boot check re-flashed the same version every ~150s, rebooting
     * before any confirm window could complete). The image itself is the
     * ground truth: manifest v <= self v = already running it. */
    if (m.ota_version <= QZ_OTA_SELF_VERSION) {
        ESP_LOGI(TAG, "no update: running image is self-version v%u (%s)",
                 (unsigned)QZ_OTA_SELF_VERSION, FW_VERSION_STRING);
        s_ota_in_progress = false;
        return;
    }
    ESP_LOGW(TAG, "update available: v%u (running floor v%u) — flashing %s",
             (unsigned)m.ota_version, (unsigned)floor, m.file);
    ota_flash_bin(&m);
    s_ota_in_progress = false;
}

static void quartz_ota_task(void *pvParameters) {
    /* self-confirm check (relevant right after an OTA reboot) */
    ota_try_confirm();

    /* Boot check: first manifest check once WiFi is up (or give up
     * after the timeout — headless/unprovisioned boards just try again
     * on the next poll multiple). */
    int waited_s = 0;
    while (!quartz_wifi_is_connected() && waited_s < OTA_BOOT_CHECK_TIMEOUT_S) {
        vTaskDelay(pdMS_TO_TICKS(2000));
        waited_s += 2;
    }
    if (quartz_wifi_is_connected()) {
        ESP_LOGI(TAG, "boot check…");
        ota_check();
    }

    /* Then: re-check on a time floor (~30s, v15) OR every 20th
     * successful work poll. v089.26 finding: work polls can be slow
     * or dead for minutes early-boot, and the poll-count multiple
     * then delays the next check indefinitely — a failed boot check
     * must retry on its own clock, not the miner's. */
    uint32_t last_checked_polls = s_work_polls;
    TickType_t last_check_tick = xTaskGetTickCount();
    uint32_t cycles = 0;
    while (1) {
        vTaskDelay(pdMS_TO_TICKS(5000));
        cycles++;
        ota_try_confirm();
        /* v18 heartbeat: every 12th cycle (~60s) prove the task is alive.
         * The 2026-12-21 mystery was total silence after the first failure
         * — with this line, a dead task is distinguishable from a looping
         * one at a glance. */
        if (cycles % 12 == 0) {
            ESP_LOGI(TAG, "ota task alive (cycle %u, wifi=%d polls=%u hwm=%u)",
                     (unsigned)cycles,
                     quartz_wifi_is_connected() ? 1 : 0,
                     (unsigned)s_work_polls,
                     (unsigned)uxTaskGetStackHighWaterMark(NULL));
        }
        if (s_force_check) {
            s_force_check = false;
            last_checked_polls = s_work_polls;
            if (quartz_wifi_is_connected()) {
                ESP_LOGI(TAG, "manual update requested — checking now…");
                ota_check();
            }
        }
        uint32_t polls = s_work_polls;
        bool time_due = (xTaskGetTickCount() - last_check_tick) >=
                        pdMS_TO_TICKS((uint32_t)OTA_RECHECK_INTERVAL_S * 1000u);
        bool polls_due = polls / OTA_POLLS_BETWEEN_CHECKS >
                         last_checked_polls / OTA_POLLS_BETWEEN_CHECKS;
        if (time_due || polls_due) {
            last_check_tick = xTaskGetTickCount();
            last_checked_polls = polls;
            if (quartz_wifi_is_connected()) {
                ota_check();
            } else {
                /* v18: name the skip — a desynced wifi state would
                 * previously skip silently (the 560s-silence suspect). */
                ESP_LOGW(TAG, "ota re-check skipped: wifi not connected");
            }
        }
    }
}

void quartz_ota_start(void) {
    if (s_task_started) return;
    s_task_started = true;
    /* Priority below mining (5) and WiFi (5): OTA must never starve the
     * hash loop. 8KB stack: sockets + mbedtls sha256 + ed25519 verify. */
    xTaskCreate(quartz_ota_task, "qz_ota", 8192, NULL, 2, NULL);
    ESP_LOGI(TAG, "OTA task started (check on boot + every %d work polls)",
             OTA_POLLS_BETWEEN_CHECKS);
}

void quartz_ota_force_check(void) {
    /* Manual `update` command: run an OTA check on the next task cycle
     * (≤5 s) instead of waiting for the poll-count multiple. */
    if (!s_task_started) quartz_ota_start();
    s_force_check = true;
}

#endif /* ESP_PLATFORM */
