# Host unit tests for the Quartz firmware HTTP reply parser (pure C, no
# framework, no ESP-IDF needed).
#
#   make test
#
# or the equivalent one-liner:
#   gcc -std=c11 -Wall -Wextra -Werror -g -fsanitize=address,undefined -I../../main -o test_http_parse test_http_parse.c ../../main/quartz_http_parse.c && ./test_http_parse

CC      ?= gcc
CFLAGS  ?= -std=c11 -Wall -Wextra -Werror -g -fsanitize=address,undefined
SRCDIR   = ../../main

test_http_parse: test_http_parse.c $(SRCDIR)/quartz_http_parse.c $(SRCDIR)/quartz_http_parse.h
	$(CC) $(CFLAGS) -I$(SRCDIR) -o $@ test_http_parse.c $(SRCDIR)/quartz_http_parse.c

test: test_http_parse
	./test_http_parse

clean:
	rm -f test_http_parse

.PHONY: test clean
