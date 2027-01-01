// SPDX-License-Identifier: Apache-2.0
// Linux CI only. Each invocation gets one untimed vector and the independent
// model's exact encoding. The timers include selection and validation.
#define _POSIX_C_SOURCE 200809L
#include "module.h"
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

enum { ROWS = 256, CALLS = 256, ROUNDS = 8 };

static uint64_t now_ns(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts)) abort();
    return (uint64_t)ts.tv_sec * 1000000000 + ts.tv_nsec;
}

int main(void) {
    uint64_t values[ROWS], expected[ROWS + 2], encoded[ROWS + 2], decoded[ROWS];
    size_t rows, words, used;
    if (scanf("%zu%zu", &rows, &words) != 2 || !rows || rows > ROWS ||
        words < 2 || words > rows + 2) return 1;
    for (size_t i = 0; i < rows; ++i)
        if (scanf("%" SCNu64, values + i) != 1) return 1;
    for (size_t i = 0; i < words; ++i)
        if (scanf("%" SCNu64, expected + i) != 1) return 1;

    for (int round = -1; round < ROUNDS; ++round) {
        uint64_t elapsed[2];
        const int calls = round < 0 ? 8 : CALLS;
        for (int pos = 0; pos < 2; ++pos) {
            const int decode = (round + pos + 2) % 2;
            if (decode) {
                for (size_t i = 0; i < rows; ++i) decoded[i] = ~values[i];
                const uint64_t t = now_ns();
                for (int i = 0; i < calls; ++i)
                    if (cb_density_decode(expected, words, decoded, rows)) abort();
                elapsed[1] = now_ns() - t;
                if (memcmp(decoded, values, rows * sizeof *values)) abort();
            } else {
                for (size_t i = 0; i < words; ++i) encoded[i] = ~expected[i];
                const uint64_t t = now_ns();
                for (int i = 0; i < calls; ++i)
                    if (cb_density_encode(values, rows, encoded, rows + 2, &used)) abort();
                elapsed[0] = now_ns() - t;
                if (used != words || memcmp(encoded, expected, words * sizeof *expected)) abort();
            }
        }
        if (round >= 0)
            printf("%d %d %" PRIu64 " %" PRIu64 "\n", round, calls, elapsed[0], elapsed[1]);
    }
}
