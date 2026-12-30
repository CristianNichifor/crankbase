// SPDX-License-Identifier: Apache-2.0
// One warm page, separate intervals for preparation and each query.
#define _POSIX_C_SOURCE 200809L
#include "freestanding/module.h"
#include "pack/module.h"
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <time.h>

enum { STRIDE = 256, WIDTH = 1500, CELLS = STRIDE * WIDTH, FILTER_CALLS = 1000 };
static uint64_t input[CELLS], page[CELLS];

static uint64_t now_ns(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts)) abort();
    return (uint64_t)ts.tv_sec * 1000000000 + ts.tv_nsec;
}

static void verify(size_t rows, const uint64_t full[5], const uint64_t filtered[4]) {
    uint64_t count = 0, total = 0, weighted = 0, projected = 0;
    for (size_t r = 0; r < rows; r++) {
        const uint64_t *row = input + r * WIDTH;
        bool keep = row[0] < 256;
        if (keep) {
            count++;
            projected += row[WIDTH - 1];
        }
        for (size_t c = 0; c < WIDTH; c++) {
            if (page[c * STRIDE + r] != row[c]) abort();
            total += row[c];
            if (keep) weighted += row[c] * (c + 1);
        }
    }
    if (full[0] != rows || full[1] != WIDTH || full[2] != count ||
        full[3] != total || full[4] != weighted) abort();
    if (filtered[0] != count || filtered[1] != projected ||
        filtered[2] != rows || filtered[3] != count) abort();
}

static void sample(size_t rows, int round) {
    uint64_t full[5] = {0}, filtered[4] = {0};
    uint64_t start = now_ns();
    for (size_t r = 0; r < rows; r++) {
        for (size_t c = 0; c < WIDTH; c++) {
            input[r * WIDTH + c] = (17 * r + 31 * c + 7) % 1024;
        }
    }
    uint64_t generated = now_ns();
    if (cb_transpose(input, rows * WIDTH, rows, WIDTH, page, CELLS)) abort();
    uint64_t packed = now_ns();
    if (cb_scan(page, CELLS, rows, full, 5)) abort();
    uint64_t scanned = now_ns();
    for (int i = 0; i < FILTER_CALLS; i++) {
        if (cb_filtered(page, CELLS, rows, WIDTH - 1, false, filtered, 4)) abort();
    }
    uint64_t end = now_ns();

    verify(rows, full, filtered);
    if (!round) return;
    // Per call, count both visits to key cells in the full scan. Skips
    // count distinct live cells untouched, excluding physical padding.
    size_t reads = filtered[2] + filtered[3];
    printf("%zu,%d,%d,%" PRIu64 ",%" PRIu64 ",%" PRIu64 ",%" PRIu64
           ",%d,%" PRIu64 ",%zu,0,%zu,%zu\n",
           rows, WIDTH, round, full[2], generated - start, packed - generated,
           scanned - packed, FILTER_CALLS, end - scanned, rows * (WIDTH + 1),
           reads, rows * WIDTH - reads);
}

int main(void) {
    puts("rows,columns,round,selected,generate_ns,transpose_ns,full_ns,filter_calls,"
         "filter_ns,full_reads,full_skipped,filter_reads,filter_skipped");
    for (size_t rows = STRIDE - 1; rows <= STRIDE; rows++) {
        for (int round = 0; round <= 6; round++) sample(rows, round);
    }
}
