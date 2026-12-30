/* quartz_http_parse.h — streaming parser for HTTP/1.x replies.
 *
 * Why: http_request() used to buffer the whole reply (headers + body) into
 * the caller's body buffer. Through Cloudflare a reply carries ~766 B of
 * headers alone, so a 512 B caller buffer filled up with headers and the
 * JSON body never landed (refused shares printed "no reason given"; worse,
 * the accepted/adopted marker lives in the body, so a LANDED block was
 * misreported as refused).
 *
 * Fix: the caller feeds raw socket bytes in small pieces; this parser
 * discards the header block (detecting the "\r\n\r\n" terminator across
 * piece boundaries), decodes "Transfer-Encoding: chunked" framing on the
 * fly, and copies only body bytes into the caller's buffer (capped, always
 * NUL-terminated).
 *
 * Pure C, no socket / OS / ESP dependencies: it never does I/O, which keeps
 * it host-testable (firmware/tests/host/test_http_parse.c). No dynamic
 * allocation; all scratch lives in the struct, which is sized to sit on a
 * firmware task stack next to the caller's buffers.
 */
#ifndef QUARTZ_HTTP_PARSE_H
#define QUARTZ_HTTP_PARSE_H

#include <stdbool.h>
#include <stddef.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Fixed rolling window over the header/trailer byte stream. Must be able to
 * hold the longest token matched across read boundaries —
 * "transfer-encoding:" is 18 bytes — plus the 4-byte CRLFCRLF look-back.
 * 32 is plenty; keep it small, this lives on a task stack. */
#define QZ_HTTP_WINDOW 32

typedef enum {
    QZ_HTTP_ST_STATUS = 0,   /* consuming the status line */
    QZ_HTTP_ST_HEADERS,      /* consuming header lines */
    QZ_HTTP_ST_TE_VALUE,     /* inside a Transfer-Encoding header value */
    QZ_HTTP_ST_BODY,         /* copying raw body bytes to the caller buffer */
    QZ_HTTP_ST_CHUNK_SIZE,   /* chunked: reading the hex chunk-size line */
    QZ_HTTP_ST_CHUNK_EXT,    /* chunked: skipping ";ext" after the size */
    QZ_HTTP_ST_CHUNK_DATA,   /* chunked: copying the chunk payload */
    QZ_HTTP_ST_CHUNK_CRLF,   /* chunked: consuming the CRLF after a chunk */
    QZ_HTTP_ST_TRAILER,      /* chunked: after the 0-chunk, discard trailers */
    QZ_HTTP_ST_DONE          /* chunked body complete (trailer terminator seen) */
} qz_http_state_t;

typedef struct {
    /* --- results, valid after feeding --- */
    qz_http_state_t state;
    int    status;        /* HTTP status from "HTTP/1.x NNN"; 0 if unseen */
    bool   chunked;       /* "Transfer-Encoding: chunked" seen in headers */
    bool   headers_done;  /* CRLFCRLF terminator seen */
    size_t body_len;      /* decoded body bytes written to dst (<= cap-1) */
    size_t raw_len;       /* total reply bytes consumed */
    size_t raw_mirrored;  /* raw bytes mirrored into dst while headers ran
                           * (keeps the old partial-reply behavior when the
                           * reply is truncated mid-headers; capped) */

    /* --- internals (exposed for size transparency; treat as private) --- */
    char  *dst;                 /* caller body buffer (NULL = parse only) */
    size_t cap;                 /* usable bytes in dst including the NUL */
    char   win[QZ_HTTP_WINDOW]; /* rolling tail of header/trailer bytes */
    size_t win_len;
    char   status_line[40];     /* status-line accumulator */
    size_t sl_len;
    char   te_val[QZ_HTTP_WINDOW]; /* rolling tail of the TE value, lowercased */
    size_t te_len;
    char   hex[16];             /* chunk-size hex accumulator */
    size_t hex_len;
    unsigned long chunk_rem;    /* payload bytes left in the current chunk */
    bool   crlf_cr;             /* CHUNK_CRLF: '\r' already consumed */
} qz_http_parser_t;

/* Bind the parser to a caller buffer. dst may be NULL (or cap 0) to parse
 * without storing anything; otherwise cap includes room for the NUL. */
void qz_http_parser_init(qz_http_parser_t *p, char *dst, size_t cap);

/* Feed the next piece of the reply. Byte-oriented and fully stateful:
 * pieces may split any token — status line, header names/values (so
 * "Transfer-Encoding: ch|unked" is detected), chunk framing. */
void qz_http_parser_feed(qz_http_parser_t *p, const char *data, size_t len);

/* True when further input cannot add body bytes: chunked framing finished,
 * or the body buffer is full (leftover bytes would be discarded anyway). */
bool qz_http_parser_finished(const qz_http_parser_t *p);

#ifdef __cplusplus
}
#endif
#endif /* QUARTZ_HTTP_PARSE_H */
