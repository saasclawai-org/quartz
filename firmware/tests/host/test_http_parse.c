/* test_http_parse.c — host unit tests for quartz_http_parse (plain gcc, no
 * framework). The parser is pure C with no socket/ESP dependencies, so it
 * compiles and runs on the build host.
 *
 * Build + run (one line):
 *   gcc -std=c11 -Wall -Wextra -Werror -g -fsanitize=address,undefined -I../../main -o test_http_parse test_http_parse.c ../../main/quartz_http_parse.c && ./test_http_parse
 *
 * Or: make test   (see Makefile in this directory)
 *
 * Every scripted reply is fed in piece sizes 1, 7, 100, 511, 4096 so token
 * and terminator splits land on every kind of boundary.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "quartz_http_parse.h"

static int checks = 0;
static int cases  = 0;

#define CHECK(cond) do {                                              \
    if (!(cond)) {                                                    \
        fprintf(stderr, "FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); \
        exit(1);                                                      \
    }                                                                 \
    checks++;                                                         \
} while (0)

static const size_t PIECES[] = {1, 7, 100, 511, 4096};
#define NPIECES (sizeof(PIECES) / sizeof(PIECES[0]))

/* Feed the whole reply in fixed-size pieces, honoring the early-stop. */
static void feed_pieces(qz_http_parser_t *p, const char *reply, size_t piece) {
    size_t len = strlen(reply);
    for (size_t off = 0; off < len; off += piece) {
        size_t n = (len - off < piece) ? (len - off) : piece;
        qz_http_parser_feed(p, reply + off, n);
        if (qz_http_parser_finished(p)) break;
    }
}

/* Run one case body for every piece size. */
#define FOR_EACH_PIECE(reply_var) \
    for (size_t _pi = 0; _pi < NPIECES; _pi++) { \
        cases++; \
        char reply_var; (void)reply_var; \
        const size_t piece = PIECES[_pi];

#define END_FOR_EACH_PIECE }

/* ------------------------------------------------------------------ */

static void test_plain_non_chunked(void) {
    static const char body[] = "{\"status\":\"ok\"}";
    static const char reply[] =
        "HTTP/1.1 200 OK\r\n"
        "Content-Type: application/json\r\n"
        "Server: quartz-node\r\n"
        "\r\n"
        "{\"status\":\"ok\"}";

    FOR_EACH_PIECE(r) {
        char buf[512];
        qz_http_parser_t p;
        qz_http_parser_init(&p, buf, sizeof(buf));
        feed_pieces(&p, reply, piece);
        CHECK(p.status == 200);
        CHECK(p.chunked == false);
        CHECK(p.headers_done == true);
        CHECK(p.body_len == strlen(body));
        CHECK(memcmp(buf, body, strlen(body)) == 0);
        CHECK(buf[p.body_len] == '\0');
    }
    END_FOR_EACH_PIECE
    printf("ok  plain non-chunked body (all piece sizes)\n");
}

static void test_status_codes(void) {
    /* 500 with body */
    FOR_EACH_PIECE(r) {
        char buf[256];
        qz_http_parser_t p;
        qz_http_parser_init(&p, buf, sizeof(buf));
        feed_pieces(&p,
                    "HTTP/1.0 500 Internal Server Error\r\n"
                    "\r\n"
                    "{\"error\":\"boom\"}", piece);
        CHECK(p.status == 500);
        CHECK(p.body_len == strlen("{\"error\":\"boom\"}"));
        CHECK(strcmp(buf, "{\"error\":\"boom\"}") == 0);
    }
    END_FOR_EACH_PIECE

    /* 403 refusal: the exact shape the submit caller must survive */
    FOR_EACH_PIECE(r) {
        char buf[512];
        int status = 0;
        qz_http_parser_t p;
        qz_http_parser_init(&p, buf, sizeof(buf));
        feed_pieces(&p,
                    "HTTP/1.1 403 Forbidden\r\n"
                    "Content-Type: application/json\r\n"
                    "\r\n"
                    "{\"error\":\"rejected: address not allowlisted\"}", piece);
        status = p.status;
        CHECK(status == 403);
        CHECK(strstr(buf, "\"error\":\"rejected: address not allowlisted\"") != NULL);
    }
    END_FOR_EACH_PIECE

    /* 204 with empty body — old code also returned 0 here */
    FOR_EACH_PIECE(r) {
        char buf[128];
        qz_http_parser_t p;
        qz_http_parser_init(&p, buf, sizeof(buf));
        feed_pieces(&p, "HTTP/1.1 204 No Content\r\n\r\n", piece);
        CHECK(p.status == 204);
        CHECK(p.headers_done == true);
        CHECK(p.body_len == 0);
    }
    END_FOR_EACH_PIECE
    printf("ok  status codes (200/403/500/204)\n");
}

static void test_chunked_token_split_across_pieces(void) {
    /* The task-specified split: "Transfer-Encoding: ch|unked" with the
     * token cut exactly between the two pieces. */
    {
        char buf[256];
        qz_http_parser_t p;
        qz_http_parser_init(&p, buf, sizeof(buf));
        qz_http_parser_feed(&p,
            "HTTP/1.1 200 OK\r\nServer: qz\r\nTransfer-Encoding: ch",
            strlen("HTTP/1.1 200 OK\r\nServer: qz\r\nTransfer-Encoding: ch"));
        qz_http_parser_feed(&p,
            "unked\r\n\r\nf\r\n{\"landed\":true}\r\n0\r\n\r\n",
            strlen("unked\r\n\r\nf\r\n{\"landed\":true}\r\n0\r\n\r\n"));
        CHECK(p.chunked == true);
        CHECK(p.status == 200);
        CHECK(p.body_len == strlen("{\"landed\":true}"));
        CHECK(strcmp(buf, "{\"landed\":true}") == 0);
        CHECK(p.state == QZ_HTTP_ST_DONE);
    }
    /* Same idea, but the HEADER NAME is split: "Transfer-En|coding". */
    {
        char buf[256];
        qz_http_parser_t p;
        qz_http_parser_init(&p, buf, sizeof(buf));
        qz_http_parser_feed(&p,
            "HTTP/1.1 200 OK\r\nTransfer-En",
            strlen("HTTP/1.1 200 OK\r\nTransfer-En"));
        qz_http_parser_feed(&p,
            "coding: chunked\r\n\r\nb\r\n{\"ok\":true}\r\n0\r\n\r\n",
            strlen("coding: chunked\r\n\r\nb\r\n{\"ok\":true}\r\n0\r\n\r\n"));
        CHECK(p.chunked == true);
        CHECK(strcmp(buf, "{\"ok\":true}") == 0);
    }
    printf("ok  chunked-flag detection with token split across pieces\n");
}

static void test_chunked_single_chunk(void) {
    static const char body[] = "{\"status\":\"accepted\",\"block_height\":42}";

    /* sanity: hex chunk size must match the body length */
    CHECK(strlen(body) == 39); /* 0x27 */

    FOR_EACH_PIECE(r) {
        char buf[512];
        char sized[256];
        qz_http_parser_t p;
        snprintf(sized, sizeof(sized),
                 "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
                 "%zx\r\n%s\r\n0\r\n\r\n", strlen(body), body);
        qz_http_parser_init(&p, buf, sizeof(buf));
        feed_pieces(&p, sized, piece);
        CHECK(p.chunked == true);
        CHECK(p.status == 200);
        CHECK(p.body_len == strlen(body));
        CHECK(strcmp(buf, body) == 0);
    }
    END_FOR_EACH_PIECE
    printf("ok  chunked single-chunk decode\n");
}

static void test_chunked_multi_chunk_with_ext_and_trailers(void) {
    /* 4 + 6 + 2 = "Wikipedia in"; extensions after the size, trailers
     * after the 0-chunk. */
    static const char reply[] =
        "HTTP/1.1 200 OK\r\n"
        "Transfer-Encoding: chunked\r\n"
        "Content-Type: text/plain\r\n"
        "\r\n"
        "4;ext=9\r\nWiki\r\n"
        "6\r\npedia \r\n"
        "2\r\nin\r\n"
        "0\r\n"
        "X-Checksum: 1\r\n"
        "X-Another: 2\r\n"
        "\r\n";
    static const char body[] = "Wikipedia in";

    FOR_EACH_PIECE(r) {
        char buf[128];
        qz_http_parser_t p;
        qz_http_parser_init(&p, buf, sizeof(buf));
        feed_pieces(&p, reply, piece);
        CHECK(p.chunked == true);
        CHECK(p.status == 200);
        CHECK(p.body_len == strlen(body));
        CHECK(strcmp(buf, body) == 0);
        CHECK(p.state == QZ_HTTP_ST_DONE);
    }
    END_FOR_EACH_PIECE
    printf("ok  chunked multi-chunk + extensions + trailers\n");
}

static void test_chunked_zero_length(void) {
    FOR_EACH_PIECE(r) {
        char buf[128];
        qz_http_parser_t p;
        qz_http_parser_init(&p, buf, sizeof(buf));
        feed_pieces(&p,
                    "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n",
                    piece);
        CHECK(p.chunked == true);
        CHECK(p.body_len == 0);
        CHECK(buf[0] == '\0');
    }
    END_FOR_EACH_PIECE
    printf("ok  chunked zero-length body\n");
}

static void test_body_larger_than_buffer_truncates(void) {
    /* 200 'x' bytes into a 64-byte buffer: capped at 63, NUL-terminated,
     * no overflow (ASan watches the stack buffer). */
    FOR_EACH_PIECE(r) {
        char buf[64];
        char reply[512];
        qz_http_parser_t p;
        strcpy(reply, "HTTP/1.1 200 OK\r\nContent-Length: 200\r\n\r\n");
        memset(reply + strlen(reply), 'x', 200);
        reply[strlen("HTTP/1.1 200 OK\r\nContent-Length: 200\r\n\r\n") + 200] = '\0';

        qz_http_parser_init(&p, buf, sizeof(buf));
        feed_pieces(&p, reply, piece);
        CHECK(p.headers_done == true);
        CHECK(p.body_len == 63);
        CHECK(buf[63] == '\0');
        CHECK(buf[62] == 'x');
        CHECK(buf[0] == 'x');
    }
    END_FOR_EACH_PIECE

    /* Same in chunked framing across three 15-byte chunks (45 bytes total),
     * buffer smaller than the body — framing must stay coherent while
     * truncating. */
    FOR_EACH_PIECE(r) {
        char buf[32];
        qz_http_parser_t p;
        qz_http_parser_init(&p, buf, sizeof(buf));
        feed_pieces(&p,
                    "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
                    "f\r\nAAAAAAAAAAAAAAA\r\n"
                    "f\r\nBBBBBBBBBBBBBBB\r\n"
                    "f\r\nCCCCCCCCCCCCCCC\r\n"
                    "0\r\n\r\n", piece);
        CHECK(p.body_len == 31);
        CHECK(buf[31] == '\0');
        CHECK(buf[0] == 'A');
        CHECK(buf[14] == 'A');
        CHECK(buf[15] == 'B');   /* 15 A's, then B's, then C's until the cap */
        CHECK(buf[30] == 'C');
    }
    END_FOR_EACH_PIECE
    printf("ok  body larger than buffer truncates, stays NUL-terminated\n");
}

static void test_6kb_headers_then_body(void) {
    /* THE regression: ~766 B of Cloudflare headers used to fill a 512 B
     * caller buffer so the body never landed. Build 6 KB of headers. */
    static const char body[] = "{\"status\":\"accepted\",\"block_height\":1337}";

    FOR_EACH_PIECE(r) {
        char buf[512];              /* submit caller's size */
        char reply[8192];
        size_t off = 0;
        qz_http_parser_t p;

        off += (size_t)snprintf(reply + off, sizeof(reply) - off,
                                "HTTP/1.1 200 OK\r\n");
        off += (size_t)snprintf(reply + off, sizeof(reply) - off,
                                "Date: Wed, 30 Dec 2026 10:00:00 UTC\r\n");
        for (int i = 0; off < 6000 && i < 100; i++) {
            off += (size_t)snprintf(reply + off, sizeof(reply) - off,
                                    "X-Pad-%03d: 0123456789012345678901234567890123456789"
                                    "01234567890123456789012\r\n", i);
        }
        off += (size_t)snprintf(reply + off, sizeof(reply) - off, "\r\n%s", body);
        reply[off] = '\0';
        CHECK(off > 6000);          /* actually built 6 KB of headers */

        qz_http_parser_init(&p, buf, sizeof(buf));
        feed_pieces(&p, reply, piece);
        CHECK(p.status == 200);
        CHECK(p.headers_done == true);
        CHECK(p.body_len == strlen(body));
        CHECK(strcmp(buf, body) == 0);
    }
    END_FOR_EACH_PIECE
    printf("ok  6 KB of headers then body — body lands intact in a 512 B buffer\n");
}

static void test_truncated_no_header_terminator(void) {
    /* No "\r\n\r\n" anywhere. Old code: buffer held the raw partial reply,
     * return value was its (capped) byte count. */
    static const char partial[] =
        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nX-Partial";

    FOR_EACH_PIECE(r) {
        char buf[512];
        qz_http_parser_t p;
        qz_http_parser_init(&p, buf, sizeof(buf));
        feed_pieces(&p, partial, piece);
        CHECK(p.headers_done == false);
        CHECK(p.status == 200);      /* status line was complete */
        CHECK(p.raw_len == strlen(partial));
        CHECK(p.raw_mirrored == strlen(partial));   /* < cap-1 */
        CHECK(memcmp(buf, partial, strlen(partial)) == 0);
        CHECK(buf[strlen(partial)] == '\0');
    }
    END_FOR_EACH_PIECE

    /* Truncated mid-headers, longer than the buffer: old code stopped at
     * cap-1 and returned that count — mirror must match exactly. */
    FOR_EACH_PIECE(r) {
        char buf[256];
        char reply[1024];
        qz_http_parser_t p;
        strcpy(reply, "HTTP/1.1 200 OK\r\n");
        memset(reply + strlen(reply), 'A', 900);
        reply[strlen("HTTP/1.1 200 OK\r\n") + 900] = '\0';

        qz_http_parser_init(&p, buf, sizeof(buf));
        feed_pieces(&p, reply, piece);
        CHECK(p.headers_done == false);
        CHECK(p.raw_mirrored == 255);   /* cap-1, like the old recv loop */
        CHECK(buf[255] == '\0');
    }
    END_FOR_EACH_PIECE
    printf("ok  truncated reply (no header terminator) matches old signal\n");
}

static void test_te_value_variants_and_lookalikes(void) {
    /* lowercase name+value, no space */
    {
        char buf[128];
        qz_http_parser_t p;
        qz_http_parser_init(&p, buf, sizeof(buf));
        feed_pieces(&p, "HTTP/1.1 200 OK\r\ncontent-length: 5\r\n"
                        "transfer-encoding:chunked\r\n\r\n"
                        "5\r\nhello\r\n0\r\n\r\n", 4096);
        CHECK(p.chunked == true);
        CHECK(strcmp(buf, "hello") == 0);
    }
    /* combined codings, chunked last */
    {
        char buf[128];
        qz_http_parser_t p;
        qz_http_parser_init(&p, buf, sizeof(buf));
        feed_pieces(&p, "HTTP/1.1 200 OK\r\nTransfer-Encoding: gzip, chunked\r\n"
                        "\r\n5\r\nhello\r\n0\r\n\r\n", 4096);
        CHECK(p.chunked == true);
        CHECK(strcmp(buf, "hello") == 0);
    }
    /* lookalike header name must NOT set the flag */
    {
        char buf[128];
        qz_http_parser_t p;
        qz_http_parser_init(&p, buf, sizeof(buf));
        feed_pieces(&p, "HTTP/1.1 200 OK\r\nX-Transfer-Encoding: chunked\r\n"
                        "\r\nnot-chunked-body", 4096);
        CHECK(p.chunked == false);
        CHECK(strcmp(buf, "not-chunked-body") == 0);
    }
    /* token embedded in a longer value word must NOT set the flag */
    {
        char buf[128];
        qz_http_parser_t p;
        qz_http_parser_init(&p, buf, sizeof(buf));
        feed_pieces(&p, "HTTP/1.1 200 OK\r\nTransfer-Encoding: unchunked\r\n"
                        "\r\nraw", 4096);
        CHECK(p.chunked == false);
        CHECK(strcmp(buf, "raw") == 0);
    }
    printf("ok  TE value variants + lookalike negatives\n");
}

static void test_parse_only_no_buffer(void) {
    qz_http_parser_t p;
    qz_http_parser_init(&p, NULL, 0);
    feed_pieces(&p,
                "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
                "2\r\nhi\r\n0\r\n\r\n", 7);
    CHECK(p.status == 200);
    CHECK(p.chunked == true);
    CHECK(p.state == QZ_HTTP_ST_DONE);
    CHECK(p.body_len == 0);
    printf("ok  parse-only mode (NULL buffer) — status/chunked still reported\n");
}

int main(void) {
    test_plain_non_chunked();
    test_status_codes();
    test_chunked_token_split_across_pieces();
    test_chunked_single_chunk();
    test_chunked_multi_chunk_with_ext_and_trailers();
    test_chunked_zero_length();
    test_body_larger_than_buffer_truncates();
    test_6kb_headers_then_body();
    test_truncated_no_header_terminator();
    test_te_value_variants_and_lookalikes();
    test_parse_only_no_buffer();

    printf("ALL TESTS PASSED: %d cases x piece sizes {1,7,100,511,4096}, %d checks\n",
           cases, checks);
    return 0;
}
