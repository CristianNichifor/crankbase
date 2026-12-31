// SPDX-License-Identifier: Apache-2.0
// Test-only Linux link wrapper. Pause inside the first nonempty CBU1
// WAL sync so the parent can enqueue another update before publication.
#define _POSIX_C_SOURCE 200809L
#include <signal.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

ssize_t __real_write(int fd, const void *buf, size_t count);
int __real_fsync(int fd);

static int first_wal = -1;

ssize_t __wrap_write(int fd, const void *buf, size_t count) {
    if (first_wal == -1 && fd > STDERR_FILENO && count >= 12020 && !memcmp(buf, "CBU1", 4)) {
        first_wal = fd;
    }
    return __real_write(fd, buf, count);
}

int __wrap_fsync(int fd) {
    if (fd == first_wal) {
        first_wal = -2;
        if (raise(SIGSTOP)) abort();
    }
    return __real_fsync(fd);
}
