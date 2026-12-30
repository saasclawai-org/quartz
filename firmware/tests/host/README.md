# Host tests — quartz_http_parse

`quartz_http_parse.c/.h` is a pure-C streaming parser for HTTP/1.x replies
(headers discarded, chunked decoding on the fly, body-only output). It has
no socket/ESP dependencies, so it is unit-tested on the build host.

Build + run in one line:

    gcc -std=c11 -Wall -Wextra -Werror -g -fsanitize=address,undefined -I../../main -o test_http_parse test_http_parse.c ../../main/quartz_http_parse.c && ./test_http_parse

or simply:

    make test

Every reply is fed in piece sizes 1, 7, 100, 511, 4096 to exercise token and
terminator splits on every kind of read boundary.
