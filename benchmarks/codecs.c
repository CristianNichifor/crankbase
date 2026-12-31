// SPDX-License-Identifier: Apache-2.0
// Measure validated decodes of identical 256-row columns in one process.
#define _POSIX_C_SOURCE 200809L
#include "rle/module.h"
#include "bitpack/module.h"
#include "dictionary/module.h"
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

enum { ROWS = 256, CALLS = 256, VARIANTS = 4 };
typedef int32_t (*decoder)(const uint64_t *, size_t, uint64_t *, size_t);
typedef struct {
    const char *name;
    decoder decode;
    size_t words;
    uint64_t data[ROWS + 1];
} sample;

static uint64_t now_ns(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts)) abort();
    return (uint64_t)ts.tv_sec * 1000000000 + ts.tv_nsec;
}

static uint64_t measure(const sample *s, const uint64_t *values, int calls) {
    uint64_t output[ROWS];
    if (!s->words || s->words > ROWS + 1) abort();
    memset(output, 0xff, sizeof output);
    uint64_t start = now_ns();
    for (int i = 0; i < calls; i++)
        if (s->decode(s->data, s->words, output, ROWS)) abort();
    uint64_t elapsed = now_ns() - start;
    if (memcmp(values, output, sizeof output)) abort();
    return elapsed;
}

int main(void) {
    const char *names[] = {"zero", "clustered", "skewed", "alternating", "random_10", "random_64"};
    uint64_t seed = 0xcb05;
    puts("distribution,variant,rows,encoded_bytes,round,position,calls,elapsed_ns");
    for (size_t kind = 0; kind < sizeof names / sizeof *names; kind++) {
        sample trials[VARIANTS] = {
            {"plain", cb_decode, ROWS + 1, {1}}, {"rle", cb_decode, 0, {0}},
            {"dictionary", cb_dict_decode, 0, {0}}, {"bitpack", cb_bits_decode, 0, {0}}
        };
        uint64_t *values = trials[0].data + 1;
        for (size_t i = 0; i < ROWS; i++) {
            seed = seed * UINT64_C(6364136223846793005) + 1;
            uint64_t options[] = {0, i / 16, i % 16 ? 0 : seed, i % 2, seed >> 54, seed};
            values[i] = options[kind];
        }
        if (cb_encode(values, ROWS, trials[1].data, ROWS + 1, &trials[1].words) ||
            cb_dict_encode(values, ROWS, trials[2].data, ROWS + 1, &trials[2].words) ||
            cb_bits_encode(values, ROWS, trials[3].data, ROWS + 1, &trials[3].words)) abort();
        for (int k = 0; k < VARIANTS; k++) measure(&trials[k], values, 8);
        for (int round = 0; round < 8; round++) {
            for (int pos = 0; pos < VARIANTS; pos++) {
                const sample *s = &trials[(round + pos) % VARIANTS];
                uint64_t elapsed = measure(s, values, CALLS);
                printf("%s,%s,%d,%zu,%d,%d,%d,%" PRIu64 "\n", names[kind], s->name,
                       ROWS, s->words * sizeof(uint64_t), round, pos, CALLS, elapsed);
            }
        }
    }
}
