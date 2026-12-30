// SPDX-License-Identifier: Apache-2.0
// Compare checked decoding of tagged plain words and the chosen representation.
#define _POSIX_C_SOURCE 200809L
#include "module.h"
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

enum { ROWS = 256, CALLS = 10000 };

static uint64_t now_ns(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts)) abort();
    return (uint64_t)ts.tv_sec * 1000000000 + ts.tv_nsec;
}

static uint64_t sample(const uint64_t *encoded, size_t words, const uint64_t *values, int calls) {
    uint64_t output[ROWS];
    uint64_t start = now_ns();
    for (int i = 0; i < calls; i++) {
        if (cb_decode(encoded, words, output, ROWS)) abort();
    }
    uint64_t elapsed = now_ns() - start;
    if (memcmp(values, output, sizeof output)) abort();
    return elapsed;
}

int main(void) {
    puts("distribution,variant,tag,bytes,pair,position,calls,elapsed_ns");
    const char *names[] = {"constant", "clustered", "skewed", "alternating", "random"};
    uint64_t state = 0xcb04;
    for (int kind = 0; kind < 5; kind++) {
        uint64_t plain[ROWS + 1] = {1}, chosen[ROWS + 1];
        for (size_t i = 0; i < ROWS; i++) {
            state = state * UINT64_C(6364136223846793005) + 1;
            uint64_t options[] = {42, i / 16, i % 16 == 0, i % 2, state};
            plain[i + 1] = options[kind];
        }
        size_t used = 0;
        if (cb_encode(plain + 1, ROWS, chosen, ROWS + 1, &used)) abort();
        if (used == 0 || used > ROWS + 1) abort();
        const uint64_t *data[] = {plain, chosen};
        size_t words[] = {ROWS + 1, used};
        for (int k = 0; k < 2; k++) sample(data[k], words[k], plain + 1, 100);
        for (int pair = 0; pair < 6; pair++) {
            uint64_t elapsed[2];
            for (int pos = 0; pos < 2; pos++) {
                int k = (pair + pos) % 2;
                elapsed[k] = sample(data[k], words[k], plain + 1, CALLS);
            }
            for (int pos = 0; pos < 2; pos++) {
                int k = (pair + pos) % 2;
                printf("%s,%s,%" PRIu64 ",%zu,%d,%d,%d,%" PRIu64 "\n", names[kind],
                       k ? "chosen" : "plain", data[k][0], words[k] * sizeof(uint64_t),
                       pair, pos, CALLS, elapsed[k]);
            }
        }
    }
}
