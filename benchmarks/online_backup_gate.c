// SPDX-License-Identifier: Apache-2.0
// Test-only Linux hook. Pause after opening the first HEAD descriptor,
// before its size or bytes have been read. Later HEADs belong to staging.
#define _POSIX_C_SOURCE 200809L
#include <fcntl.h>
#include <signal.h>
#include <stdarg.h>
#include <stdlib.h>
#include <string.h>
#include <sys/types.h>

int __real_openat(int dir, const char *path, int flags, ...);

int __wrap_openat(int dir, const char *path, int flags, ...) {
    static int pinned;
    int fd;
    if (flags & O_CREAT) {
        va_list args;
        va_start(args, flags);
        mode_t mode = va_arg(args, mode_t);
        va_end(args);
        fd = __real_openat(dir, path, flags, mode);
    } else {
        fd = __real_openat(dir, path, flags);
    }
    if (fd >= 0 && !pinned && !strcmp(path, "ANCHORED.HEAD") && getenv("CB_PAUSE_BACKUP")) {
        pinned = 1;
        raise(SIGSTOP);
    }
    return fd;
}
