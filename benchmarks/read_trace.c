// SPDX-License-Identifier: Apache-2.0
// Linux linker wrappers for counting successful regular-file reads.
#define _GNU_SOURCE
#define _LARGEFILE64_SOURCE

#include <errno.h>
#include <inttypes.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <unistd.h>

static _Atomic uint64_t read_calls;
static _Atomic uint64_t read_bytes;

static void record_read(int fd, ssize_t count) {
    if (count < 0) return;
    int saved_errno = errno;
    struct stat info;
    if (fstat(fd, &info) == 0 && S_ISREG(info.st_mode)) {
        atomic_fetch_add_explicit(&read_calls, 1, memory_order_relaxed);
        atomic_fetch_add_explicit(&read_bytes, (uint64_t)count, memory_order_relaxed);
    }
    errno = saved_errno;
}

ssize_t __real_read(int fd, void *buffer, size_t count);
ssize_t __wrap_read(int fd, void *buffer, size_t count) {
    ssize_t result = __real_read(fd, buffer, count);
    record_read(fd, result);
    return result;
}

ssize_t __real_pread(int fd, void *buffer, size_t count, off_t offset);
ssize_t __wrap_pread(int fd, void *buffer, size_t count, off_t offset) {
    ssize_t result = __real_pread(fd, buffer, count, offset);
    record_read(fd, result);
    return result;
}

ssize_t __real_pread64(int fd, void *buffer, size_t count, off64_t offset);
ssize_t __wrap_pread64(int fd, void *buffer, size_t count, off64_t offset) {
    ssize_t result = __real_pread64(fd, buffer, count, offset);
    record_read(fd, result);
    return result;
}

static void report_reads(void) {
    fprintf(stderr, "calls=%" PRIu64 " bytes=%" PRIu64 "\n",
            atomic_load_explicit(&read_calls, memory_order_relaxed),
            atomic_load_explicit(&read_bytes, memory_order_relaxed));
}

__attribute__((constructor)) static void register_reporter(void) {
    if (atexit(report_reads) != 0) abort();
}
