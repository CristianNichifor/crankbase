// SPDX-License-Identifier: Apache-2.0
// Linux test executable with a client issuing a mutation after startup,
// or a fault during repair before the service accepts its first client.
#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <unistd.h>

ssize_t __real_write(int fd, const void *buf, size_t count);
int __real_fsync(int fd);
int __real_renameat(int from_dir, const char *from, int to_dir, const char *to);
ssize_t __real_send(int fd, const void *buf, size_t count, int flags);

static int armed, short_write;

static int active(void) {
    return armed || getenv("CB_ANCHORED_REPAIR");
}

static unsigned directories;

static void trace(char byte) {
    if (__real_write(STDERR_FILENO, &byte, 1) != 1) abort();
}

// Record the actual call sequence so a missing barrier or premature ACK fails.
static char before(char operation) {
    trace(operation);
    const char *fault = getenv("CB_ANCHORED_FAULT");
    if (!fault || fault[0] != operation) return 0;
    if (fault[1] == 'B') raise(SIGKILL);
    if (fault[1] == 'P') raise(SIGSTOP);
    if (fault[1] == 'E') errno = EIO;
    return fault[1];
}

static void after(char action, int success) {
    if (action == 'A' && success) {
        trace('+');
        raise(SIGKILL);
    }
}

static int append_mode(int fd) {
    int flags = fcntl(fd, F_GETFL);
    if (flags < 0) abort();
    return flags & O_APPEND;
}

ssize_t __wrap_write(int fd, const void *buf, size_t count) {
    if (!active() || fd <= STDERR_FILENO) return __real_write(fd, buf, count);
    if (short_write) {
        errno = EIO;
        return -1;
    }
    char action = before(append_mode(fd) ? 'W' : 'H');
    if (action == 'E') return -1;
    if (action == 'T') {
        // Report a genuine short transfer, then fail attempts to finish it.
        short_write = 1;
        if (count < 2) abort();
        ssize_t n = __real_write(fd, buf, count / 2);
        if (n != (ssize_t)(count / 2)) abort();
        trace('/');
        return n;
    }
    ssize_t n = __real_write(fd, buf, count);
    after(action, n == (ssize_t)count);
    return n;
}

int __wrap_fsync(int fd) {
    if (!active()) return __real_fsync(fd);
    struct stat status;
    if (fstat(fd, &status)) abort();
    char operation = S_ISDIR(status.st_mode) ? (directories++ ? 'F' : 'D')
                                             : (append_mode(fd) ? 'S' : 'M');
    char action = before(operation);
    if (action == 'E') return -1;
    int result = __real_fsync(fd);
    after(action, result == 0);
    return result;
}

int __wrap_renameat(int from_dir, const char *from, int to_dir, const char *to) {
    const char *target = getenv("CB_ANCHORED_REPAIR") ? "ANCHORED.WAL" : "ANCHORED.HEAD";
    if (active() && !strcmp(to, target)) directories = 0;
    char action = active() && !strcmp(to, target) ? before('P') : 0;
    if (action == 'E') return -1;
    int result = __real_renameat(from_dir, from, to_dir, to);
    after(action, result == 0);
    return result;
}

ssize_t __wrap_send(int fd, const void *buf, size_t count, int flags) {
    char action = armed ? before('R') : 0;
    ssize_t n = __real_send(fd, buf, count, flags);
    after(action, n == (ssize_t)count);
    // Startup always ends with ReadyForQuery. Normally skip recovery I/O.
    if (n >= 6 && !memcmp((const char *)buf + n - 6, "Z\0\0\0\5I", 6)) armed = 1;
    return n;
}
