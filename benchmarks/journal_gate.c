// SPDX-License-Identifier: Apache-2.0
// Linux test builds only. Target the second journal append, never the
// initialization sync or the optional marker and directory syncs.
#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <signal.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

ssize_t __real_write(int fd, const void *buf, size_t count);
int __real_fsync(int fd);

static int fail_sync_fd = -1;

ssize_t __wrap_write(int fd, const void *buf, size_t count) {
    static unsigned groups;
    if (fd > STDERR_FILENO && count > 64 &&
        (!memcmp(buf, "CBJ1", 4) || !memcmp(buf, "CBJ2", 4)) && ++groups == 2) {
        const char *fault = getenv("CB_JOURNAL_FAULT");
        if (!fault) abort();
        if (!strcmp(fault, "tear")) {
            size_t torn = count / 2 + 1;
            if (__real_write(fd, buf, torn) != (ssize_t)torn) abort();
            raise(SIGSTOP);
            abort();  // A stopped process must never resume this write.
        }
        if (strcmp(fault, "sync")) abort();
        fail_sync_fd = fd;
    }
    return __real_write(fd, buf, count);
}

int __wrap_fsync(int fd) {
    if (fd == fail_sync_fd) {
        if (__real_write(STDERR_FILENO, "EIO", 3) != 3) abort();
        errno = EIO;
        return -1;
    }
    return __real_fsync(fd);
}
