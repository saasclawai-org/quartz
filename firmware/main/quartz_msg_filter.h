/* quartz_msg_filter.h — pure-logic message-feed filtering (host-testable). */
#ifndef QUARTZ_MSG_FILTER_H
#define QUARTZ_MSG_FILTER_H

#include <stdbool.h>
#include <stddef.h>

/* True when a message's data_text starts with the QIP-0001 'CAL1' magic
 * (calibration receipt — board-side mail display must skip it). */
bool quartz_msg_is_cal1_receipt(const char *text);

/* Dedup callback: true when the 16-char normalized txid was already seen. */
typedef bool (*quartz_msg_seen_fn)(const char *txid);

/* Scan a messages feed starting at `scan` (points anywhere in the JSON
 * body; objects are located by '{'). Returns a pointer to the first
 * displayable message object — a message with a non-empty txid that is
 * not already seen and is NOT a 'CAL1' calibration receipt — and copies
 * its normalized 16-char txid + data_text into the out buffers.
 * Returns NULL when the whole feed is seen entries and/or receipts
 * (caller keeps its existing no-new-messages path). Never marks txids
 * seen; the caller does that after acting on the returned message. */
const char *quartz_msg_pick_displayable(const char *scan,
                                        quartz_msg_seen_fn seen_fn,
                                        char *txid16, size_t txid_sz,
                                        char *text, size_t text_sz);

#endif /* QUARTZ_MSG_FILTER_H */
