// SPDX-License-Identifier: Apache-2.0
// Test-only checks for admission ordering, revocation and partial writes.
#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>

int __real_openat(int dir, const char *path, int flags, ...);
ssize_t __real_send(int fd, const void *buf, size_t count, int flags);

int __wrap_openat(int dir, const char *path, int flags, ...) {
    static int paused;
    if ((flags & O_ACCMODE) != O_RDONLY || (flags & (O_CREAT | O_TRUNC))) abort();
    if (!strcmp(path, "1") && getenv("CB_FORBID_FIRST_STORE")) abort();
    int fd = __real_openat(dir, path, flags);
    if (fd >= 0 && !paused && !strcmp(path, "HYBRID.CHECKPOINT") && getenv("CB_PAUSE_TENANT")) {
        paused = 1;
        raise(SIGSTOP);
    }
    return fd;
}

ssize_t __wrap_send(int fd, const void *buf, size_t count, int flags) {
    static int attempt;
    if (count == 40 && getenv("CB_SHORT_REPLY")) {
        if (++attempt == 1) {
            errno = EAGAIN;
            return -1;
        }
        if (attempt == 2) count = 3;
    }
    return __real_send(fd, buf, count, flags);
}
