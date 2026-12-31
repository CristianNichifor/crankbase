// SPDX-License-Identifier: Apache-2.0
// Linux-only diagnostics for single-threaded generation writer and exporter.
// Keep the trace outside the engine heap and emit it only on shutdown.
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdlib.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

enum kind { WRITE, APPEND_SYNC, FILE_SYNC, DIRECTORY_SYNC };

struct event {
    uint64_t start, end, total, longest;
    uint32_t bytes;
    uint16_t count, kind;
};
static struct event events[262144];
static struct header {
    char magic[4];
    uint32_t used;
    uint64_t start, end;
} header = {.magic = {'C', 'G', 'I', '1'}};
_Static_assert(sizeof(struct event) == 40 && sizeof(header) == 24, "unexpected padding");

extern ssize_t __real_write(int, const void *, size_t);
extern int __real_fsync(int);

static uint64_t now(void) {
    struct timespec t;
    if (clock_gettime(CLOCK_MONOTONIC, &t)) abort();
    return (uint64_t)t.tv_sec * 1000000000 + t.tv_nsec;
}

static void record(enum kind kind, uint64_t start, uint64_t end, uint32_t bytes) {
    uint64_t elapsed = end - start;
    // Aggregate short runs of exporter writes. Keep each slow call and
    // every barrier intact, including the final generation switch.
    if (header.used && kind == WRITE && elapsed < 100000) {
        struct event *prev = &events[header.used - 1];
        if (prev->kind == WRITE && prev->longest < 100000 && prev->count < 256 &&
                end - prev->start <= 2000000 && bytes <= UINT32_MAX - prev->bytes) {
            prev->count++;
            prev->end = end;
            prev->bytes += bytes;
            prev->total += elapsed;
            if (prev->longest < elapsed) prev->longest = elapsed;
            return;
        }
    }
    if (header.used == sizeof events / sizeof events[0]) abort();
    events[header.used++] = (struct event){start, end, elapsed, elapsed, bytes, 1, kind};
}

ssize_t __wrap_write(int fd, const void *buf, size_t count) {
    // The shutdown signal handler writes an eight-byte eventfd notification.
    if (fd <= 2) return __real_write(fd, buf, count);
    if (count == 8) {
        struct stat st;
        if (fstat(fd, &st) || !S_ISREG(st.st_mode)) return __real_write(fd, buf, count);
    }
    uint64_t start = now();
    ssize_t n = __real_write(fd, buf, count);
    int saved = errno;
    if (n > 0) record(WRITE, start, now(), n);
    errno = saved;
    return n;
}

int __wrap_fsync(int fd) {
    struct stat st;
    int flags = fcntl(fd, F_GETFL);
    if (flags < 0 || fstat(fd, &st)) abort();
    enum kind kind = S_ISDIR(st.st_mode) ? DIRECTORY_SYNC :
                     (flags & O_APPEND) ? APPEND_SYNC : FILE_SYNC;
    uint64_t start = now();
    int result = __real_fsync(fd);
    int saved = errno;
    if (!result) record(kind, start, now(), 0);
    errno = saved;
    return result;
}

static void emit(const void *src, size_t len) {
    const char *ptr = src;
    while (len) {
        ssize_t n = __real_write(STDERR_FILENO, ptr, len);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) abort();
        len -= n;
        ptr += n;
    }
}

__attribute__((constructor)) static void begin(void) {
    header.start = now();
}

__attribute__((destructor)) static void finish(void) {
    header.end = now();
    emit(&header, sizeof header);
    emit(events, header.used * sizeof events[0]);
}
