// SPDX-License-Identifier: Apache-2.0
// Time repeated calls on one warm, prebuilt page. Each call crosses the C ABI.
#define _POSIX_C_SOURCE 200809L
#include "module.h"
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <time.h>

enum { STRIDE = 256, CALLS = 10000, PAIRS = 6 };
typedef int32_t (*scan_fn)(const uint64_t *, size_t, size_t, size_t, uint64_t *, size_t);

static uint64_t now_ns(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts)) abort();
    return (uint64_t)ts.tv_sec * 1000000000 + ts.tv_nsec;
}

static uint64_t sample(scan_fn scan, const uint64_t *page, size_t rows,
                       uint64_t count, uint64_t sum, int calls) {
    uint64_t out[2] = {0, 0};
    uint64_t start = now_ns();
    for (int i = 0; i < calls; i++) {
        if (scan(page, 2 * STRIDE, rows, 1, out, 2)) abort();
    }
    uint64_t elapsed = now_ns() - start;
    if (out[0] != count || out[1] != sum) abort();
    return elapsed;
}

int main(void) {
    scan_fn scans[] = {cb_scalar, cb_vector};
    const char *names[] = {"scalar", "vector"};
    puts("rows,cutoff,calls,pair,position,variant,selected,sum,elapsed_ns");
    for (size_t rows = 255; rows <= STRIDE; rows++) {
        for (unsigned cutoff = 0; cutoff <= STRIDE; cutoff += 64) {
            uint64_t page[2 * STRIDE], count = 0, sum = 0;
            for (size_t i = 0; i < STRIDE; i++) {
                int keep = (73 * i + 19) % STRIDE < cutoff;
                page[i] = keep ? 255 : 256;
                page[STRIDE + i] = 1009 * i + 31;
                if (keep && i < rows) {
                    count++;
                    sum += page[STRIDE + i];
                }
            }
            for (int k = 0; k < 2; k++) sample(scans[k], page, rows, count, sum, 100);
            for (int pair = 0; pair < PAIRS; pair++) {
                uint64_t elapsed[2];
                for (int pos = 0; pos < 2; pos++) {
                    int k = (pair + pos) % 2;
                    elapsed[k] = sample(scans[k], page, rows, count, sum, CALLS);
                }
                for (int pos = 0; pos < 2; pos++) {
                    int k = (pair + pos) % 2;
                    printf("%zu,%u,%d,%d,%d,%s,%" PRIu64 ",%" PRIu64 ",%" PRIu64 "\n",
                           rows, cutoff, CALLS, pair, pos, names[k], count, sum, elapsed[k]);
                }
            }
        }
    }
}
