/* quartz_msg_filter.c — pure-logic message-feed filtering (host-testable).
 *
 * Board-side mail-poll display filter: QIP-0001 calibration receipts
 * (data_text starting with the 'CAL1' magic — 4-byte magic + 12-byte
 * struct, see reference-node/quartz/qip0001.py) must not surface as
 * "MAIL from : CAL1O5..." garbage on boards. Node-side verification
 * paths are untouched; this only affects the mail-poll display feed.
 */
#include "quartz_msg_filter.h"

#include <stdio.h>
#include <string.h>

bool quartz_msg_is_cal1_receipt(const char *text)
{
    return text != NULL && strncmp(text, "CAL1", 4) == 0;
}

/* Minimal key-string extractor for flat JSON objects (matches the
 * json_find_string behavior used by the firmware poller: first
 * occurrence of "key" followed by a quoted string value). */
static bool msgf_json_find_string(const char *json, const char *key,
                                  char *out, size_t out_len)
{
    char pattern[64];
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
    if (len >= out_len) len = out_len - 1;
    memcpy(out, p, len);
    out[len] = '\0';
    return true;
}

const char *quartz_msg_pick_displayable(const char *scan,
                                        quartz_msg_seen_fn seen_fn,
                                        char *txid16, size_t txid_sz,
                                        char *text, size_t text_sz)
{
    if (!scan) return NULL;

    const char *p = strchr(scan, '{');
    while (p) {
        char txid_raw[80] = {0};
        char txid[17] = {0};
        char body[161] = {0};

        msgf_json_find_string(p, "txid", txid_raw, sizeof(txid_raw));
        msgf_json_find_string(p, "data_text", body, sizeof(body));
        strncpy(txid, txid_raw, 16);

        if (body[0] != '\0' && txid[0] != '\0' && !seen_fn(txid)) {
            /* v090.2: skip QIP-0001 calibration receipts — do not
             * mark their txid seen, keep scanning for a real message. */
            if (quartz_msg_is_cal1_receipt(body)) {
                p = strchr(p + 1, '{');
                continue;
            }
            if (txid_sz && txid16) strncpy(txid16, txid, txid_sz);
            if (text_sz && text) strncpy(text, body, text_sz);
            return p;
        }

        p = strchr(p + 1, '{');
    }

    return NULL;   /* no new displayable messages — all seen / receipts */
}
