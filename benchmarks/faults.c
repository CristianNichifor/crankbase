// SPDX-License-Identifier: Apache-2.0
// Test-only Linux link harness. Trace the loader's file operations to stderr.
// A single numbered operation can fail or terminate this disposable process.
#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/stat.h>
#include <unistd.h>

ssize_t __real_write(int fd, const void *buf, size_t count);
int __real_fsync(int fd);
int __real_renameat(int from_dir, const char *from, int to_dir, const char *to);

static void interrupt_process(void) {
    raise(SIGKILL);
    abort();
}

// Fault selector is one action character and a one-based call index.
static char event(char operation) {
    static unsigned long index;
    index++;
    if (__real_write(STDERR_FILENO, &operation, 1) != 1) abort();
    const char *target = getenv("CB_TEST_FAULT");
    if (!target || !target[0] || strtoul(target + 1, NULL, 10) != index) return 0;
    if (*target == 'B') interrupt_process();
    if (*target == 'E') errno = EIO;
    return *target;
}

ssize_t __wrap_write(int fd, const void *buf, size_t count) {
    if (fd <= STDERR_FILENO) return __real_write(fd, buf, count);
    char fault = event('W');
    if (fault == 'E') return -1;
    if (fault == 'T' || fault == 'S') {
        if (count < 2) abort();
        count /= 2;
    }
    ssize_t written = __real_write(fd, buf, count);
    if (fault == 'T' || fault == 'A') {
        if (written != (ssize_t)count) abort();
        interrupt_process();
    }
    return written;
}

int __wrap_fsync(int fd) {
    struct stat info;
    if (fstat(fd, &info)) abort();
    char fault = event(S_ISDIR(info.st_mode) ? 'D' : 'F');
    if (fault == 'E') return -1;
    int status = __real_fsync(fd);
    if (fault == 'A' && status == 0) interrupt_process();
    return status;
}

int __wrap_renameat(int from_dir, const char *from, int to_dir, const char *to) {
    char fault = event('R');
    if (fault == 'E') return -1;
    int status = __real_renameat(from_dir, from, to_dir, to);
    if (fault == 'A' && status == 0) interrupt_process();
    return status;
}
