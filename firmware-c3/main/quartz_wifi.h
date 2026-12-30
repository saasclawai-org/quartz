/**
 * quartz_wifi.h — WiFi + Mining Protocol Client for Quartz ESP32
 *
 * Provides:
 * - WiFi provisioning via captive portal (first boot)
 * - NVS credential storage
 * - TCP connection to Quartz reference node
 * - Mining protocol: get work, submit shares
 */

#ifndef QUARTZ_WIFI_H
#define QUARTZ_WIFI_H

#include <stdint.h>
#include <stdbool.h>
#include <stddef.h>

/* Quartz node this miner talks to. Override with
 * -DNODE_HOST=\"192.168.1.50\" (e.g. your own Raspberry Pi gateway)
 * or edit the default here and rebuild. */
#ifndef NODE_HOST
#define NODE_HOST   "quartzchain.net"
#endif

#ifdef __cplusplus
extern "C" {
#endif

/* WiFi states */
typedef enum {
    QZ_WIFI_UNPROVISIONED = 0,
    QZ_WIFI_CONNECTING,
    QZ_WIFI_CONNECTED,
    QZ_WIFI_PORTAL_ACTIVE,
    QZ_WIFI_ERROR,
} qz_wifi_state_t;

/* Mining protocol states */
typedef enum {
    QZ_MINING_IDLE = 0,
    QZ_MINING_FETCHING_WORK,
    QZ_MINING_HAS_WORK,
    QZ_MINING_SUBMITTING,
    QZ_MINING_SUBMITTED,
} qz_mining_state_t;

/* Block template from node */
typedef struct {
    uint8_t  header[80];       /* Block header to mine on */
    uint32_t target_bits;      /* Difficulty target */
    uint32_t height;           /* Block height */
    char     job_id[32];       /* Job ID from server */
} qz_block_template_t;

/* Current state */
extern qz_wifi_state_t g_wifi_state;
extern qz_mining_state_t g_mining_state;

/* Runtime node endpoint (captive-portal configurable, NVS-backed;
 * falls back to the NODE_HOST/NODE_PORT compile-time defaults) */
const char *quartz_wifi_node_host(void);
int         quartz_wifi_node_port(void);

/* === Lifecycle === */

/**
 * Initialize WiFi subsystem.
 * If credentials exist in NVS → connect to AP.
 * If not → start captive portal for provisioning.
 */
void quartz_wifi_init(void);
void quartz_wifi_set_full_power(void);
void quartz_wifi_set_coex_power(void);   /* v083: MIN_MODEM — BLE pair window */
void quartz_wifi_set_credentials(const char *ssid, const char *pass);  /* v089.9: BLE provisioning */
bool quartz_wifi_has_creds(void);        /* v089.10: setup-incomplete gate for BLE */
int  quartz_wifi_consecutive_failures(void); /* v089.24: WiFi fail streak (BLE status JSON) */

/* v089.21 — WiFi UX: serial provisioning + plain-English diagnostics.
 * Norman's Dec 18 recovery saga: one typo'd password cost an hour because
 * the portal hid behind a 20-min BLE window and reasons printed raw. */
void quartz_wifi_save_creds_serial(const char *ssid, const char *pass); /* 'wifi <ssid> <pass>' */
bool quartz_wifi_get_stored_ssid(char *out, size_t n);                  /* 'wifi status' */
void quartz_wifi_request_portal(void);                                  /* 'portal' — reboot into AP now */
int  quartz_wifi_last_disconnect_reason(void);                          /* -1 = none since boot */
const char *quartz_wifi_reason_str(int reason);                         /* plain-English reason map */

/**
 * Check if WiFi is connected.
 */
bool quartz_wifi_is_connected(void);

/**
 * Wait for WiFi connection (blocking, up to timeout_ms).
 */
bool quartz_wifi_wait_connected(int timeout_ms);

/**
 * Get current IP address string (or NULL if not connected).
 */
const char *quartz_wifi_get_ip(void);

/* v077: portal channel discovery ('meshscan' / 'meshch' console) */
void quartz_wifi_scan_dump(void);
void quartz_wifi_save_mesh_channel(int8_t ch);

/* === Mining Protocol === */

/**
 * Fetch block template from reference node.
 * Returns QZ_OK on success, template filled in.
 */
int quartz_mining_get_work(qz_block_template_t *tmpl);
int quartz_mining_get_work_for(const char *address, qz_block_template_t *tmpl);

/**
 * Submit a found block (nonce that meets target).
 *
 * phase1-A result codes:
 *   0 = landed — 2xx reply with "status":"accepted" (templates mode)
 *       or "adopted" (adopt mode)
 *  -1 = Wi-Fi offline
 *  -2 = transport failure (no HTTP reply: connect/DNS/socket) — caller
 *       may stash and retry
 *  -3 = node refusal (4xx/5xx, or a reply without an accepted/adopted
 *       status) — definitive; caller must NOT stash/retry. reason (if
 *       non-NULL) receives "HTTP <code>: <node error text>".
 * landed_height (if non-NULL) receives the landed block height from the
 *       node's "block_height" reply field on success (0 otherwise) —
 *       phase1-B anchors forward it to the finder in the RESULT frame.
 */
int quartz_mining_submit(const char *job_id, uint64_t nonce, const uint8_t header[80],
                         char *reason, size_t reason_sz, uint32_t *landed_height);

/**
 * Check if the node is reachable.
 */
bool quartz_mining_node_reachable(void);

/* === Messaging === */

/* Latest message from the chain */
typedef struct {
    char from[32];
    char text[160];
    int  block_height;
    bool confirmed;
} qz_message_t;

/* Fetch latest message from node. Returns 0 on success. */
int quartz_messages_get_latest(qz_message_t *msg);

/* Send a message via the chain. Returns 0 on success. */
int quartz_messages_send(const char *from, const char *to, const char *text);

/**
 * Public HTTP request to the Quartz node.
 * Returns response body length, or negative on error.
 */
int quartz_http_request(const char *method, const char *path,
                         const char *body, char *response, size_t resp_size);

/* === Captive Portal Seed Provisioning === */

/**
 * Set seed phrase for captive portal /seed endpoint.
 * Called by main.c after wallet creation.
 */
void quartz_wifi_portal_set_seed(const char words[12][12], const char *address);

/**
 * Check if seed was confirmed via captive portal.
 */
bool quartz_wifi_portal_seed_confirmed(void);

#ifdef __cplusplus
}
#endif

#endif // QUARTZ_WIFI_H
