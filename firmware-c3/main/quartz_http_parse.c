/* quartz_http_parse.c — see quartz_http_parse.h for the design notes.
 *
 * Byte-at-a-time state machine. Everything is O(piece-size) with tiny
 * constants; the only cross-boundary state lives in the struct (rolling
 * window + accumulators), so any recv chunking produces identical results.
 */
#include "quartz_http_parse.h"

#include <string.h>

static char ci_lower(char c) {
    if (c >= 'A' && c <= 'Z') return (char)(c - 'A' + 'a');
    return c;
}

/* Append one byte to the rolling window, dropping the oldest byte when full. */
static void win_push(qz_http_parser_t *p, char b) {
    if (p->win_len == sizeof(p->win))
        memmove(p->win, p->win + 1, sizeof(p->win) - 1);
    else
        p->win_len++;
    p->win[p->win_len - 1] = b;
}

static bool win_ends_with(const qz_http_parser_t *p, const char *s, size_t n) {
    if (p->win_len < n) return false;
    return memcmp(p->win + p->win_len - n, s, n) == 0;
}

static bool win_ends_with_ci(const qz_http_parser_t *p, const char *s, size_t n) {
    if (p->win_len < n) return false;
    for (size_t i = 0; i < n; i++)
        if (ci_lower(p->win[p->win_len - n + i]) != ci_lower(s[i])) return false;
    return true;
}

/* Parse "HTTP/1.x NNN" out of the accumulated status line (first line). */
static void parse_status_line(qz_http_parser_t *p) {
    p->status = 0;
    if (p->sl_len < 12 || strncmp(p->status_line, "HTTP/", 5) != 0) return;
    const char *sp = memchr(p->status_line, ' ', p->sl_len);
    if (!sp) return;
    sp++;
    int v = 0, digits = 0;
    while (digits < 3 && *sp >= '0' && *sp <= '9') {
        v = v * 10 + (*sp - '0');
        sp++;
        digits++;
    }
    if (digits == 3) p->status = v;
}

/* Mirror header-phase bytes into dst so a reply truncated mid-headers looks
 * exactly like it did under the old whole-reply buffering (raw bytes in the
 * buffer, capped at cap-1, NUL-terminated). */
static void mirror_put(qz_http_parser_t *p, char b) {
    if (p->dst && p->raw_mirrored + 1 < p->cap)
        p->dst[p->raw_mirrored++] = b;
    if (p->dst && p->cap) p->dst[p->raw_mirrored] = '\0';
}

/* Copy one body byte into the caller buffer, capped, NUL kept current. */
static void body_put(qz_http_parser_t *p, char b) {
    if (p->dst && p->cap && p->body_len + 1 < p->cap)
        p->dst[p->body_len++] = b;
    if (p->dst && p->cap) p->dst[p->body_len] = '\0';
}

/* Finalize a Transfer-Encoding value (lowercase tail): "chunked" as a
 * comma/whitespace-delimited token sets the chunked flag. The token must
 * END the value or be followed by a delimiter; because chunked must be the
 * last transfer coding (RFC 9112 §6.1) and the tail window keeps the last
 * QZ_HTTP_WINDOW bytes of the value, the token is always visible even for
 * values longer than the window. */
static void finish_te_value(qz_http_parser_t *p) {
    static const char tok[] = "chunked";
    const size_t tlen = sizeof(tok) - 1;
    if (p->te_len < tlen) return;
    for (size_t i = 0; i + tlen <= p->te_len; i++) {
        if (memcmp(p->te_val + i, tok, tlen) != 0) continue;
        bool start_ok = (i == 0) ||
                        p->te_val[i - 1] == ',' ||
                        p->te_val[i - 1] == ' ' ||
                        p->te_val[i - 1] == '\t';
        bool end_ok = (i + tlen == p->te_len) ||
                      p->te_val[i + tlen] == ',' ||
                      p->te_val[i + tlen] == ';' ||
                      p->te_val[i + tlen] == ' ' ||
                      p->te_val[i + tlen] == '\t';
        if (start_ok && end_ok) {
            p->chunked = true;
            return;
        }
    }
}

/* Headers finished: reset the buffer cursor to body mode. */
static void start_body(qz_http_parser_t *p) {
    p->headers_done = true;
    p->body_len = 0;
    if (p->dst && p->cap) p->dst[0] = '\0';
    if (p->chunked) {
        p->hex_len = 0;
        p->chunk_rem = 0;
        p->state = QZ_HTTP_ST_CHUNK_SIZE;
    } else {
        p->state = QZ_HTTP_ST_BODY;
    }
}

static void hex_put(qz_http_parser_t *p, char b) {
    if (p->hex_len < sizeof(p->hex)) p->hex[p->hex_len++] = b;
}

/* End of a chunk-size line: parse hex, route to data or (0-size) trailer. */
static void finish_chunk_size(qz_http_parser_t *p) {
    unsigned long v = 0;
    for (size_t i = 0; i < p->hex_len; i++) {
        char c = ci_lower(p->hex[i]);
        unsigned d = (c <= '9') ? (unsigned)(c - '0')
                                : (unsigned)(c - 'a' + 10);
        v = v * 16UL + d;
    }
    p->chunk_rem = v;
    if (v == 0) {
        /* Last chunk seen. Seed the window with the CRLF that ended the
         * size line, then consume trailer bytes until CRLFCRLF — this also
         * covers the common no-trailer "0\r\n\r\n" (only one CRLF left). */
        p->win_len = 0;
        p->win[p->win_len++] = '\r';
        p->win[p->win_len++] = '\n';
        p->state = QZ_HTTP_ST_TRAILER;
    } else {
        p->state = QZ_HTTP_ST_CHUNK_DATA;
    }
}

void qz_http_parser_init(qz_http_parser_t *p, char *dst, size_t cap) {
    memset(p, 0, sizeof(*p));
    p->dst = dst;
    p->cap = (dst && cap) ? cap : 0;
    p->state = QZ_HTTP_ST_STATUS;
    if (p->dst && p->cap) p->dst[0] = '\0';
}

void qz_http_parser_feed(qz_http_parser_t *p, const char *data, size_t len) {
    for (size_t i = 0; i < len; i++) {
        char b = data[i];
        p->raw_len++;

        switch (p->state) {
        case QZ_HTTP_ST_STATUS:
        case QZ_HTTP_ST_HEADERS:
        case QZ_HTTP_ST_TE_VALUE: {
            win_push(p, b);
            mirror_put(p, b);

            if (p->state == QZ_HTTP_ST_STATUS) {
                if (p->sl_len < sizeof(p->status_line))
                    p->status_line[p->sl_len++] = b;
                if (b == '\n' || p->sl_len == sizeof(p->status_line)) {
                    parse_status_line(p);
                    p->state = QZ_HTTP_ST_HEADERS;
                }
            } else if (p->state == QZ_HTTP_ST_HEADERS) {
                /* "transfer-encoding:" detected across piece boundaries.
                 * The byte before the token must start a header line
                 * ('\n' or stream start) so a header named
                 * "X-Transfer-Encoding" can not trip the value state. */
                if (win_ends_with_ci(p, "transfer-encoding:", 18) &&
                    (p->win_len == 18 || p->win[p->win_len - 19] == '\n')) {
                    p->state = QZ_HTTP_ST_TE_VALUE;
                    p->te_len = 0;
                }
            } else { /* QZ_HTTP_ST_TE_VALUE */
                if (b == '\n') {
                    finish_te_value(p);
                    p->state = QZ_HTTP_ST_HEADERS;
                } else if (b != '\r') {
                    if (p->te_len == sizeof(p->te_val))
                        memmove(p->te_val, p->te_val + 1,
                                sizeof(p->te_val) - 1);
                    else
                        p->te_len++;
                    p->te_val[p->te_len - 1] = ci_lower(b);
                }
            }

            /* End of headers? "\r\n\r\n" — possibly split across pieces. */
            if (win_ends_with(p, "\r\n\r\n", 4)) {
                if (p->state == QZ_HTTP_ST_TE_VALUE)
                    finish_te_value(p);   /* defensive; '\n' handles it */
                start_body(p);
            }
            break;
        }

        case QZ_HTTP_ST_BODY:
            body_put(p, b);
            break;

        case QZ_HTTP_ST_CHUNK_SIZE:
            if ((b >= '0' && b <= '9') || (b >= 'a' && b <= 'f') ||
                (b >= 'A' && b <= 'F'))
                hex_put(p, b);
            else if (b == ';')
                p->state = QZ_HTTP_ST_CHUNK_EXT;
            else if (b == '\n')
                finish_chunk_size(p);
            /* '\r' (and anything else before '\n') is framing noise */
            break;

        case QZ_HTTP_ST_CHUNK_EXT:
            if (b == '\n') finish_chunk_size(p);
            break;

        case QZ_HTTP_ST_CHUNK_DATA:
            body_put(p, b);
            if (--p->chunk_rem == 0) {
                p->state = QZ_HTTP_ST_CHUNK_CRLF;
                p->crlf_cr = false;
            }
            break;

        case QZ_HTTP_ST_CHUNK_CRLF:
            if (b == '\r') {
                p->crlf_cr = true;
            } else if (b == '\n') {
                p->state = QZ_HTTP_ST_CHUNK_SIZE;
                p->hex_len = 0;
                p->crlf_cr = false;
            } else {
                /* malformed framing — resync into size parsing */
                p->state = QZ_HTTP_ST_CHUNK_SIZE;
                p->hex_len = 0;
                p->crlf_cr = false;
                hex_put(p, b);
            }
            break;

        case QZ_HTTP_ST_TRAILER:
            win_push(p, b);
            if (win_ends_with(p, "\r\n\r\n", 4))
                p->state = QZ_HTTP_ST_DONE;
            break;

        case QZ_HTTP_ST_DONE:
        default:
            /* body complete — ignore the rest */
            break;
        }
    }
}

bool qz_http_parser_finished(const qz_http_parser_t *p) {
    if (p->state == QZ_HTTP_ST_DONE) return true;
    /* Buffer full: every further body byte would be discarded anyway. */
    if (p->headers_done && p->dst && p->cap && p->body_len + 1 >= p->cap)
        return true;
    return false;
}
