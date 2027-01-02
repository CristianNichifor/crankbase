// SPDX-License-Identifier: Apache-2.0
// Test-only Linux instrumentation. The bounded writer uses O_APPEND
// exclusively for JOURNAL or JOURNAL.NEXT. Distinguish the startup file
// and directory barriers from the barriers after a complete group write.
#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <fcntl.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <unistd.h>

int __real_fsync(int);
int __real_fdatasync(int);
ssize_t __real_write(int, const void *, size_t);
ssize_t __real_send(int, const void *, size_t, int);

static unsigned groups;
static int opening;
static int interrupted;

static int fault(const char *mode) {
    const char *selected = getenv("CB_DATA_FAULT");
    return selected && !strcmp(selected, mode);
}

static void mark(char event) {
    if (__real_write(STDERR_FILENO, &event, 1) != 1) abort();
}

static int reject(char event, int error) {
    mark(event);
    errno = error;
    return -1;
}

ssize_t __wrap_write(int fd, const void *buf, size_t count) {
    if (fd > STDERR_FILENO && count >= 4 && !memcmp(buf, "CBJ2", 4)) {
        ++groups;
        mark('W');
    }
    return __real_write(fd, buf, count);
}

int __wrap_fsync(int fd) {
    struct stat status;
    int flags = fcntl(fd, F_GETFL);
    if (flags < 0 || fstat(fd, &status)) abort();
    if (opening && S_ISDIR(status.st_mode)) {
        opening = 0;
        if (fault("directory")) return reject('d', EIO);
        mark('D');
    }
    if ((flags & O_APPEND) && S_ISREG(status.st_mode)) {
        if (!groups) {
            opening = 1;
            if (fault("startup")) return reject('f', EIO);
        }
        if (groups == 2 && fault("fallback")) return reject('f', EIO);
        mark('F');
    }
    return __real_fsync(fd);
}

int __wrap_fdatasync(int fd) {
    int flags = fcntl(fd, F_GETFL);
    if (!groups || flags < 0 || !(flags & O_APPEND)) abort();
    if (groups == 2) {
        if (fault("data")) return reject('e', EIO);
        if (fault("interrupt") && !interrupted) {
            interrupted = 1;
            return reject('i', EINTR);
        }
        if (fault("unsupported") || fault("fallback")) return reject('u', EOPNOTSUPP);
        if (fault("missing")) return reject('u', ENOSYS);
        if (fault("invalid")) return reject('u', EINVAL);
    }
    mark('S');
    return __real_fdatasync(fd);
}

ssize_t __wrap_send(int fd, const void *buf, size_t count, int flags) {
    static size_t sent;
    ssize_t n = __real_send(fd, buf, count, flags);
    if (n > 0) {
        sent += (size_t)n;
        while (sent >= 16) {
            mark('A');
            sent -= 16;
        }
    }
    return n;
}
