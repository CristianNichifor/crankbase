// SPDX-License-Identifier: Apache-2.0
// Optional offline control. No Zstd code is linked into the engine.
// Build against matching distro headers/library. Static context APIs
// reserve caller-owned space and may differ between Zstd versions.
#define _POSIX_C_SOURCE 200809L
#define ZSTD_STATIC_LINKING_ONLY
#include <zstd.h>

#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

enum { INPUT_LIMIT = 512 * 1024 };
static unsigned char input[INPUT_LIMIT], decoded[INPUT_LIMIT];
static unsigned char encoded[ZSTD_COMPRESSBOUND(INPUT_LIMIT)];

static size_t parse_limit(const char *text) {
    size_t value = 0;
    for (; *text; ++text) {
        if (*text < '0' || *text > '9') return 0;
        unsigned digit = (unsigned)(*text - '0');
        if (value > (SIZE_MAX - digit) / 10) return 0;
        value = value * 10 + digit;
    }
    return value;
}

static uint64_t now_ns(void) {
    struct timespec t;
    if (clock_gettime(CLOCK_MONOTONIC, &t)) {
        perror("clock_gettime");
        exit(1);
    }
    return (uint64_t)t.tv_sec * UINT64_C(1000000000) + (uint64_t)t.tv_nsec;
}

int main(int argc, char **argv) {
    size_t budget;
    if (argc != 3 || (strcmp(argv[1], "1") && strcmp(argv[1], "3")) ||
        !(budget = parse_limit(argv[2]))) {
        fputs("usage: cold_zstd {1|3} WORKSPACE_BYTES\n", stderr);
        return 2;
    }
    int level = argv[1][0] - '0';
    if (ZSTD_versionNumber() != ZSTD_VERSION_NUMBER ||
        ZSTD_compressBound(INPUT_LIMIT) != sizeof encoded) {
        fputs("incompatible Zstd header and library\n", stderr);
        return 1;
    }
    size_t size = fread(input, 1, sizeof input, stdin);
    if (fgetc(stdin) != EOF) {
        fputs("input exceeds 524288 bytes\n", stderr);
        return 2;
    }
    if (ferror(stdin)) {
        fputs("input read failed\n", stderr);
        return 1;
    }

    // Admit the full level-specific estimate even for tiny inputs. Reuse
    // one aligned allocation, never both contexts at once. These numbers
    // measure reserved workspace, excluding I/O arrays and process RSS.
    size_t encoder = ZSTD_estimateCCtxSize(level);
    size_t decoder = ZSTD_estimateDCtxSize();
    if (ZSTD_isError(encoder) || ZSTD_isError(decoder) || !encoder || !decoder) {
        fputs("cannot size Zstd contexts\n", stderr);
        return 1;
    }
    size_t required = encoder > decoder ? encoder : decoder;
    if (required > budget) {
        fprintf(stderr, "{\"level\":%d,\"input_bytes\":%zu,\"workspace_limit_bytes\":%zu,"
                "\"zstd_version\":\"%s\",\"reason\":\"insufficient_workspace\","
                "\"encoder_workspace_bytes\":%zu,\"decoder_workspace_bytes\":%zu,"
                "\"workspace_allocated_bytes\":0}\n",
                level, size, budget, ZSTD_versionString(), encoder, decoder);
        return 3;
    }
    void *arena = NULL;
    if (posix_memalign(&arena, 8, required)) {
        fputs("cannot allocate Zstd workspace\n", stderr);
        return 1;
    }
    ZSTD_CCtx *compressor = ZSTD_initStaticCCtx(arena, encoder);
    if (!compressor) {
        free(arena);
        fputs("cannot initialize static compressor\n", stderr);
        return 1;
    }
    uint64_t start = now_ns();
    size_t bytes = ZSTD_compressCCtx(compressor, encoded, sizeof encoded, input, size, level);
    uint64_t encode_ns = now_ns() - start;
    if (ZSTD_isError(bytes) || !bytes || bytes > ZSTD_compressBound(size)) {
        free(arena);
        fputs("compression failed\n", stderr);
        return 1;
    }
    ZSTD_DCtx *decompressor = ZSTD_initStaticDCtx(arena, decoder);
    if (!decompressor) {
        free(arena);
        fputs("cannot initialize static decompressor\n", stderr);
        return 1;
    }
    start = now_ns();
    size_t restored = ZSTD_decompressDCtx(decompressor, decoded, sizeof decoded, encoded, bytes);
    uint64_t decode_ns = now_ns() - start;
    free(arena);
    if (ZSTD_isError(restored) || restored != size || memcmp(input, decoded, size)) {
        fputs("roundtrip failed\n", stderr);
        return 1;
    }
    if (fwrite(encoded, 1, bytes, stdout) != bytes || fflush(stdout)) {
        fputs("output write failed\n", stderr);
        return 1;
    }
    fprintf(stderr, "{\"level\":%d,\"input_bytes\":%zu,\"compressed_bytes\":%zu,"
            "\"roundtrip_bytes\":%zu,\"workspace_limit_bytes\":%zu,"
            "\"encoder_workspace_bytes\":%zu,\"decoder_workspace_bytes\":%zu,"
            "\"workspace_allocated_bytes\":%zu,\"destination_limit_bytes\":%zu,"
            "\"encode_ns\":%" PRIu64 ",\"decode_ns\":%" PRIu64 ","
            "\"zstd_version\":\"%s\",\"roundtrip\":true}\n",
            level, size, bytes, restored, budget, encoder, decoder, required, sizeof encoded,
            encode_ns, decode_ns, ZSTD_versionString());
    return ferror(stderr) ? 1 : 0;
}
