/**
 * quartz_mesh.h — ESP-NOW Mesh Networking for Quartz Miners
 *
 * Boards within WiFi range discover each other via ESP-NOW broadcast
 * and relay mining data peer-to-peer:
 *
 *   - WORK:  A board with WiFi shares block templates with offline peers
 *   - FOUND: A board that found a block relays it to a connected peer for submission
 *   - SYNC:  Periodic peer list sync (who's online, who has WiFi)
 *
 * Topology: flat mesh. Every board broadcasts on a fixed ESP-NOW channel.
 * No routing — direct peer-to-peer within radio range (~200m line-of-sight).
 *
 * Channel: 1 (same as ESP-NOW test bench)
 * Max peers: 8 (ESP-NOW hardware limit is ~20, 8 is sane for nearby miners)
 * Payload:  up to 250 bytes per ESP-NOW packet (multi-packet for block headers)
 *
 * License: MIT
 */

#ifndef QUARTZ_MESH_H
#define QUARTZ_MESH_H

#include <stdint.h>
#include <stdbool.h>
#include "quartz_wifi.h"

#ifdef __cplusplus
extern "C" {
#endif

/* ============================================================
 * Mesh message types (1 byte packet ID)
 * ============================================================ */

#define QZ_MESH_HELLO       0x01   /* Discovery: "I'm here" — MAC + capabilities */
#define QZ_MESH_WORK        0x02   /* Block template relay (80B header + target + height + job_id) */
#define QZ_MESH_FOUND      0x03   /* Block found: header + nonce — relay to connected peer */
#define QZ_MESH_PEER_LIST   0x04   /* Peer list sync */
#define QZ_MESH_ACK         0x05   /* Acknowledgement */
#define QZ_MESH_WORK_REQ    0x06   /* v076: headless board requests work paying ITS wallet address */
/* phase1-B: anchor → finder report — what happened to the find we relayed
 * for you (directed unicast; see qz_mesh_result_t) */
#define QZ_MESH_RESULT      0x07

/* Capabilities flags (in HELLO) */
#define QZ_CAP_HAS_WIFI    0x01   /* This board has WiFi connection to node */
#define QZ_CAP_IS_MINING   0x02   /* This board is actively mining */
/* phase1-B: cluster anchor — pauses own mining, serves WORK_REQ, relays
 * each heard FOUND exactly once, reports results back to finders */
#define QZ_CAP_IS_ANCHOR   0x04

/* ============================================================
 * Data structures
 * ============================================================ */

/* Mesh peer entry */
typedef struct {
    uint8_t  mac[6];
    uint8_t  caps;         /* QZ_CAP_* flags */
    uint32_t last_seen;    /* Unix-ish timestamp (uptime seconds) */
    uint32_t height;       /* Last known block height from this peer */
} qz_mesh_peer_t;

/* Work packet (fits in single ESP-NOW payload: 1 + 80 + 4 + 4 + 32 = 121 bytes) */
typedef struct {
    uint8_t  type;           /* QZ_MESH_WORK */
    uint8_t  header[80];     /* Block header */
    uint32_t target_bits;    /* Difficulty target */
    uint32_t height;         /* Block height */
    char     job_id[32];     /* Job ID from server */
} __attribute__((packed)) qz_mesh_work_t;

/* Found-block packet (1 + 80 + 8 = 89 bytes) */
typedef struct {
    uint8_t  type;          /* QZ_MESH_FOUND */
    uint8_t  header[80];    /* Block header that was mined */
    uint64_t nonce;         /* Nonce that met target */
} __attribute__((packed)) qz_mesh_found_t;

/* Hello packet (1 + 6 + 1 + 4 = 12 bytes) */
typedef struct {
    uint8_t  type;          /* QZ_MESH_HELLO */
    uint8_t  mac[6];        /* Sender MAC */
    uint8_t  caps;          /* Capabilities */
    uint32_t height;       /* Current block height */
} __attribute__((packed)) qz_mesh_hello_t;

/* Work request packet (1 + 6 + 40 = 47 bytes) — v076 per-board payouts:
 * a headless (or node-unreachable) board asks for work paying ITS wallet;
 * a connected peer fetches a template for that address and replies with a
 * directed QZ_MESH_WORK packet. Found-block relay is unchanged. */
typedef struct {
    uint8_t  type;          /* QZ_MESH_WORK_REQ */
    uint8_t  mac[6];        /* Requester MAC (for the directed reply) */
    char     address[40];   /* Requester's payout address */
} __attribute__((packed)) qz_mesh_work_req_t;

/* Result packet (1 + 16 + 8 + 1 + 4 = 30 bytes) — phase1-B: sent DIRECTED
 * to the finder's MAC by an anchor that submitted the finder's FOUND to
 * the node. header_prefix is the first 16 bytes of the 80-byte mined
 * header — enough for the finder to match its find without shipping all
 * 80 bytes. */
#define QZ_RESULT_LANDED   0x01   /* relay landed — node accepted/adopted */
#define QZ_RESULT_REFUSED  0x02   /* node refused the relay (definitive) */
#define QZ_RESULT_FAILED   0x03   /* transport failure — never reached the node */

typedef struct {
    uint8_t  type;               /* QZ_MESH_RESULT */
    uint8_t  header_prefix[16];  /* first 16 bytes of the mined header */
    uint64_t nonce;              /* nonce that was submitted */
    uint8_t  outcome;            /* QZ_RESULT_* */
    uint32_t height;             /* landed block height (0 = not landed) */
} __attribute__((packed)) qz_mesh_result_t;

/* ============================================================
 * API
 * ============================================================ */

/**
 * Initialize ESP-NOW mesh.
 * Must be called AFTER WiFi is initialized.
 * Returns QZ_OK on success.
 */
int quartz_mesh_init(void);

/**
 * Broadcast current work to mesh peers.
 * Called when we get fresh work from the node.
 */
void quartz_mesh_share_work(const qz_block_template_t *tmpl);

/**
 * Broadcast a found block to mesh peers.
 * Called when we find a block (for relay to connected peers).
 */
void quartz_mesh_share_found(const uint8_t header[80], uint64_t nonce);

/**
 * Check if we received work from a mesh peer.
 * Returns 0 and fills tmpl if work is available, -1 otherwise.
 * Consumes the work (subsequent calls return -1 until new work arrives).
 */
int quartz_mesh_get_work(qz_block_template_t *tmpl);

/**
 * v076: Broadcast a work request carrying OUR wallet address.
 * A connected peer fetches a template paying that address and replies
 * with a directed QZ_MESH_WORK packet.
 */
void quartz_mesh_request_work(const char *address);

/**
 * v076: Poll for a pending work request from a peer. Returns 0 and fills
 * address/mac if pending, -1 otherwise. Caller should fetch a template
 * paying that address and send it via quartz_mesh_send_work_to().
 */
int quartz_mesh_get_work_req(char address[40], uint8_t mac[6]);

/**
 * v076: Send a work template to a specific peer (directed, not broadcast).
 */
void quartz_mesh_send_work_to(const uint8_t mac[6], const qz_block_template_t *tmpl);

/**
 * Check if we received a found block from a mesh peer.
 * Returns 0 and fills header/nonce if available, -1 otherwise.
 * The caller should submit this to the node on behalf of the peer.
 * src_mac (if non-NULL) receives the finder's MAC — phase1-B anchors use
 * it to send a directed QZ_MESH_RESULT back.
 */
int quartz_mesh_get_found(uint8_t header[80], uint64_t *nonce, uint8_t src_mac[6]);

/**
 * phase1-B: cluster anchor mode (serial 'anchor on|off', NVS-stored,
 * default off). While on, the caller pauses its own mining and instead
 * relays each heard FOUND exactly once (dedupe on header+nonce) and
 * serves WORK_REQ; HELLO announces QZ_CAP_IS_ANCHOR instead of
 * QZ_CAP_IS_MINING.
 */
void quartz_mesh_set_anchor(bool on);
bool quartz_mesh_anchor_active(void);

/**
 * phase1-B: send a directed RESULT to the finder's MAC reporting what
 * happened to its find after the anchor submitted it (outcome + landed
 * height).
 */
void quartz_mesh_send_result(const uint8_t finder_mac[6], const uint8_t header[80],
                             uint64_t nonce, uint8_t outcome, uint32_t height);

/**
 * phase1-C: member side — true while an anchor (a peer whose HELLO
 * announced QZ_CAP_IS_ANCHOR) is in the peer table. Members keep their
 * own FOUND relay suppressed while this holds so one board submits per
 * find; the anchor's RESULT frame carries the verdict back.
 */
bool quartz_mesh_anchor_present(void);

/**
 * phase1-C: member side — consume a directed RESULT frame from an
 * anchor (verdict on our find). Returns 0 and fills header_prefix/
 * nonce/outcome/height when a report is pending (any out-param may be
 * NULL), -1 otherwise.
 */
int quartz_mesh_get_result(uint8_t header_prefix[16], uint64_t *nonce,
                           uint8_t *outcome, uint32_t *height);

/**
 * Update our capabilities (re-broadcast HELLO with new caps).
 */
void quartz_mesh_update_caps(uint8_t caps);

/**
 * Update our chain height (announced in HELLO beacons).
 */
void quartz_mesh_update_height(uint32_t height);

/**
 * Get peer list for display/stats.
 * Returns peer count, fills peers array (max 8).
 */
int quartz_mesh_get_peers(qz_mesh_peer_t *peers, int max_count);

/**
 * Check if mesh is initialized and running.
 */
bool quartz_mesh_is_active(void);

/**
 * Periodic maintenance — call every ~10 seconds from main loop.
 * Prunes stale peers, re-broadcasts HELLO.
 */
void quartz_mesh_step(uint32_t uptime_sec);

#ifdef __cplusplus
}
#endif

#endif /* QUARTZ_MESH_H */
