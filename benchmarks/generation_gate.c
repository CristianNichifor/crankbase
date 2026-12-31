// SPDX-License-Identifier: Apache-2.0
// Test-only Linux gates at the first journal handoff and checkpoint.
// A fresh writer publishes ACTIVE once for startup and once at cutover.
#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <signal.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

ssize_t __real_write(int fd, const void *buf, size_t count);
int __real_renameat(int from_dir, const char *from, int to_dir, const char *to);
int __real_unlinkat(int dir, const char *path, int flags);

static char gate(char operation) {
    const char *fault = getenv("CB_GENERATION_FAULT");
    if (!fault || *fault != operation) return 0;
    if (__real_write(STDERR_FILENO, fault, 2) != 2) abort();
    if (fault[1] == 'B') raise(SIGKILL);
    if (fault[1] == 'E') errno = EIO;
    if (fault[1] == 'P') raise(SIGSTOP);
    return fault[1];
}

static int finish(char fault, int result) {
    if (fault == 'A' && result == 0) raise(SIGKILL);
    return result;
}

int __wrap_renameat(int from_dir, const char *from, int to_dir, const char *to) {
    static unsigned published;
    char fault = 0;
    if (!strcmp(to, "ACTIVE") && ++published == 2) fault = gate('C');
    if (!strcmp(to, "m0000000000000001")) fault = gate('M');
    if (fault == 'E') return -1;
    return finish(fault, __real_renameat(from_dir, from, to_dir, to));
}

int __wrap_unlinkat(int dir, const char *path, int flags) {
    char fault = !strcmp(path, "j0000000000000001") ? gate('U') : 0;
    if (fault == 'E') return -1;
    return finish(fault, __real_unlinkat(dir, path, flags));
}

ssize_t __wrap_write(int fd, const void *buf, size_t count) {
    // Pin a deterministic point before the first page reaches disk.
    if (fd > STDERR_FILENO && count == 80 && !memcmp(buf, "CBS1", 4)) {
        char fault = gate('W');
        if (fault == 'E') return -1;
        if (fault == 'T') {
            if (__real_write(fd, buf, count / 2) != (ssize_t)(count / 2)) abort();
            raise(SIGKILL);
        }
    }
    return __real_write(fd, buf, count);
}
