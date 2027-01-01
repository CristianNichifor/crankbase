// SPDX-License-Identifier: Apache-2.0
// Hosted timing and correctness driver for plain, adaptive, and delta scans.
#define _POSIX_C_SOURCE 200809L
#include "module.h"
#include <inttypes.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

enum { ROWS = 256, MASK_WORDS = 4, MODES = 3, TRIALS = 7, BENCH_ITERATIONS = 8192, CHECK_ITERATIONS = 16 };

typedef struct {
    const char *name;
    uint64_t values[ROWS];
} dataset;

typedef struct {
    const char *name;
    size_t mode;
    size_t encoded_words;
    uint64_t encoded[258];
} scan_mode;

typedef struct {
    uint64_t lower;
    uint64_t upper;
    size_t count;
    uint64_t mask[MASK_WORDS];
} query;

static uint64_t now_ns(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) abort();
    return (uint64_t)ts.tv_sec * UINT64_C(1000000000) + (uint64_t)ts.tv_nsec;
}

static uint64_t fnv_byte(uint64_t state, uint8_t byte) {
    return (state ^ byte) * UINT64_C(1099511628211);
}

static uint64_t fnv_word(uint64_t state, uint64_t word) {
    for (unsigned i = 0; i < 8; ++i) {
        state = fnv_byte(state, (uint8_t)word);
        word >>= 8;
    }
    return state;
}

static void set_mask(uint64_t mask[MASK_WORDS], size_t row) {
    mask[row / 64] |= UINT64_C(1) << (row % 64);
}

static query make_query(const dataset *data, size_t dataset_id, size_t trial, size_t iteration) {
    const size_t a = (iteration * 37 + trial * 19 + dataset_id * 11) % ROWS;
    const size_t b = (iteration * 91 + trial * 7 + dataset_id * 23) % ROWS;
    query result = {0};
    result.lower = data->values[a] < data->values[b] ? data->values[a] : data->values[b];
    result.upper = data->values[a] < data->values[b] ? data->values[b] : data->values[a];
    if ((iteration + trial + dataset_id) % 8 == 7) {
        result.lower = UINT64_MAX;
        result.upper = 0;
    }
    for (size_t row = 0; row < ROWS; ++row) {
        if (result.lower <= result.upper && result.lower <= data->values[row] &&
            data->values[row] <= result.upper) {
            set_mask(result.mask, row);
            ++result.count;
        }
    }
    return result;
}

static size_t make_dataset(dataset *out) {
    static const char *const names[] = {"constant", "timestamp", "clustered", "counter"};
    for (size_t kind = 0; kind < sizeof names / sizeof names[0]; ++kind) {
        out[kind].name = names[kind];
        for (size_t row = 0; row < ROWS; ++row) {
            switch (kind) {
            case 0: out[kind].values[row] = 7; break;
            case 1: out[kind].values[row] = UINT64_C(1700000000000) + row * UINT64_C(1000); break;
            case 2: out[kind].values[row] = row / 32; break;
            case 3: out[kind].values[row] = row * row + row; break;
            default: abort();
            }
        }
    }
    return sizeof names / sizeof names[0];
}

static void make_modes(const dataset *data, scan_mode modes[MODES]) {
    modes[0] = (scan_mode){"plain", 0, ROWS, {0}};
    modes[1] = (scan_mode){"density", 1, 0, {0}};
    modes[2] = (scan_mode){"delta", 2, 0, {0}};
    if (cb_integer_density(data->values, ROWS, modes[1].encoded, 258, &modes[1].encoded_words) != 0 ||
        cb_integer_delta(data->values, ROWS, modes[2].encoded, 258, &modes[2].encoded_words) != 0)
        abort();
    memcpy(modes[0].encoded, data->values, sizeof data->values);
    for (size_t mode = 1; mode < MODES; ++mode)
        if (modes[mode].encoded_words < 2 || modes[mode].encoded_words > 258) abort();
}

typedef struct {
    size_t count;
    uint64_t mask[MASK_WORDS];
} result;

static uint64_t measure(const scan_mode *mode, const query *queries, size_t iterations,
                        bool timed, uint64_t *total_matches, uint64_t *digest) {
    result output[BENCH_ITERATIONS];
    memset(output, 0, sizeof output);
    const uint64_t start = timed ? now_ns() : 0;
    for (size_t i = 0; i < iterations; ++i) {
        const query *q = &queries[i];
        if (cb_integer_scan(mode->mode, mode->encoded, mode->encoded_words,
                            q->lower, q->upper, output[i].mask, MASK_WORDS, &output[i].count) != 0)
            abort();
    }
    const uint64_t elapsed = timed ? now_ns() - start : 0;
    uint64_t total = 0;
    uint64_t hash = UINT64_C(14695981039346656037);
    for (size_t i = 0; i < iterations; ++i) {
        const result *r = &output[i];
        if (r->count != queries[i].count || memcmp(r->mask, queries[i].mask, sizeof r->mask)) abort();
        total += r->count;
        hash = fnv_word(hash, r->count);
        for (size_t limb = 0; limb < MASK_WORDS; ++limb) hash = fnv_word(hash, r->mask[limb]);
    }
    *total_matches = total;
    *digest = hash;
    return elapsed;
}

int main(int argc, char **argv) {
    bool bench = false;
    if (argc == 2 && strcmp(argv[1], "--bench") == 0) bench = true;
    else if (argc != 1) return 2;

    dataset data[4];
    const size_t datasets = make_dataset(data);
    const size_t trials = bench ? TRIALS : 1;
    const size_t iterations = bench ? BENCH_ITERATIONS : CHECK_ITERATIONS;
    if (bench) puts("dataset,mode,encoded_words,trial,iterations,ns,total_matches,digest");
    for (size_t d = 0; d < datasets; ++d) {
        scan_mode modes[MODES];
        make_modes(&data[d], modes);
        for (size_t trial = 0; trial < trials; ++trial) {
            query queries[BENCH_ITERATIONS];
            for (size_t i = 0; i < iterations; ++i)
                queries[i] = make_query(&data[d], d, trial, i);
            for (size_t position = 0; position < MODES; ++position) {
                scan_mode *mode = &modes[(trial + position) % MODES];
                uint64_t total_matches, digest;
                const uint64_t elapsed = measure(mode, queries, iterations, bench,
                                                 &total_matches, &digest);
                if (bench)
                    printf("%s,%s,%zu,%zu,%zu,%" PRIu64 ",%" PRIu64 ",%016" PRIx64 "\n",
                           data[d].name, mode->name, mode->encoded_words, trial,
                           iterations, elapsed, total_matches, digest);
            }
        }
    }
    return 0;
}
