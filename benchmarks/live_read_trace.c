// SPDX-License-Identifier: Apache-2.0
// Test-only Linux instrumentation for the full-page WINNERS fixture.
#define _POSIX_C_SOURCE 200809L
#include <stdint.h>
#include <stdlib.h>
#include <unistd.h>

ssize_t __real_pread(int fd, void *data, size_t count, off_t offset);

ssize_t __wrap_pread(int fd, void *data, size_t count, off_t offset) {
    ssize_t result = __real_pread(fd, data, count, offset);
    if (count == 128 * 40 && result == (ssize_t)count) {
        uint64_t position = (uint64_t)offset;
        if (write(STDERR_FILENO, &position, sizeof position) != sizeof position) abort();
    }
    return result;
}
