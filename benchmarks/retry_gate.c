// SPDX-License-Identifier: Apache-2.0
// Linux-only single writer probe. Delay exactly the first nonempty journal
// barrier and disconnect before sending the one post-window ACK.
#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

static struct sync_event {
    uint64_t before, entered, finished, size;
} events[1024];
static uint64_t used, dropped[2];

static uint64_t now(void) {
    struct timespec value;
    if (clock_gettime(CLOCK_MONOTONIC, &value) != 0) abort();
    return (uint64_t)value.tv_sec * 1000000000 + value.tv_nsec;
}

int __real_fsync(int fd);
int __wrap_fsync(int fd) {
    int flags = fcntl(fd, F_GETFL);
    struct stat status;
    if (flags < 0 || fstat(fd, &status)) abort();
    if (!(flags & O_APPEND) || !S_ISREG(status.st_mode) || !status.st_size)
        return __real_fsync(fd);
    if (used == sizeof events / sizeof events[0]) abort();
    struct sync_event *event = &events[used++];
    event->size = (uint64_t)status.st_size;
    event->before = now();
    if (used == 1) {
        const char *delay = getenv("CB_RETRY_STALL_MS");
        if (!delay) abort();
        long ms = strtol(delay, NULL, 10);
        if (ms != 5 && ms != 50 && ms != 500) abort();
        struct timespec remaining = {0, ms * 1000000};
        while (nanosleep(&remaining, &remaining)) {
            if (errno != EINTR) abort();
        }
    }
    event->entered = now();
    int result = __real_fsync(fd);
    int saved = errno;
    event->finished = now();
    errno = saved;
    return result;
}

ssize_t __real_send(int fd, const void *buf, size_t count, int flags);
ssize_t __wrap_send(int fd, const void *buf, size_t count, int flags) {
    if (count == sizeof dropped && !dropped[0]) {
        const char *loss = getenv("CB_RETRY_LOSS");
        if (!loss) abort();
        uint64_t sequence;
        memcpy(&sequence, buf, sizeof sequence);
        if (sequence == strtoull(loss, NULL, 10)) {
            if (shutdown(fd, SHUT_WR)) abort();
            memcpy(dropped, buf, count);
            return (ssize_t)count;
        }
    }
    return __real_send(fd, buf, count, flags);
}

static void emit(const void *src, size_t len) {
    const char *p = src;
    while (len) {
        ssize_t n = write(STDERR_FILENO, p, len);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) abort();
        p += n;
        len -= n;
    }
}

__attribute__((destructor)) static void report(void) {
    emit(dropped, sizeof dropped);
    emit(events, used * sizeof events[0]);
}
