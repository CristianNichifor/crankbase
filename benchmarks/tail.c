// SPDX-License-Identifier: Apache-2.0
// Measure conversion of a single final page between two in-memory layouts.
#define _POSIX_C_SOURCE 200809L
#include "module.h"
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

enum { WIDTH = 1500, STRIDE = 256, WORDS = WIDTH * STRIDE, CALLS = 8 };
static uint64_t page[WORDS], packed[WORDS], decoded[WORDS];

static uint64_t now_ns(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts)) abort();
    return (uint64_t)ts.tv_sec * 1000000000 + ts.tv_nsec;
}

static void sample(size_t live, int unpack, int round) {
    const size_t words = WIDTH * live;
    if (unpack) memset(decoded, 0xff, sizeof decoded);
    else memset(packed, 0xff, words * sizeof *packed);
    uint64_t start = now_ns();
    for (int i = 0; i < CALLS; i++) {
        int status = unpack ? cb_tail_unpack(packed, words, live, decoded, WORDS)
                            : cb_tail_pack(page, WORDS, live, packed, words);
        if (status) abort();
    }
    uint64_t elapsed = now_ns() - start;
    if (unpack) {
        if (memcmp(decoded, page, sizeof page)) abort();
    } else {
        for (size_t c = 0; c < WIDTH; c++)
            if (memcmp(packed + c * live, page + c * STRIDE, live * sizeof *page)) abort();
    }
    if (round >= 0)
        printf("%zu,%zu,%zu,%s,%d,%d,%" PRIu64 "\n", live, sizeof page,
               words * sizeof *packed, unpack ? "unpack" : "pack", round, CALLS, elapsed);
}

int main(void) {
    const size_t lengths[] = {1, 2, 8, 64, 128, 255, 256};
    puts("rows,page_bytes,compact_bytes,stage,round,calls,elapsed_ns");
    for (size_t k = 0; k < sizeof lengths / sizeof *lengths; k++) {
        size_t live = lengths[k];
        memset(page, 0, sizeof page);
        for (size_t c = 0; c < WIDTH; c++)
            for (size_t i = 0; i < live; i++)
                page[c * STRIDE + i] = UINT64_MAX - c * STRIDE - i;
        sample(live, 0, -1);
        sample(live, 1, -1);
        for (int round = 0; round < 6; round++) {
            sample(live, round % 2, round);
            sample(live, 1 - round % 2, round);
        }
    }
}
