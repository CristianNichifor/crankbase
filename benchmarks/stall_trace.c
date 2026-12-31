// SPDX-License-Identifier: Apache-2.0
// Linux test build of the single-threaded CBU1 writer. Keep observations
// outside the Crank heap. Flush the trace only after the server stops.
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdlib.h>
#include <sys/epoll.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

enum kind { WAIT, WAL, MANIFEST, DIRECTORY };

struct event {
    uint64_t begin_ns, end_ns;
    uint32_t pre_nv, pre_niv, post_nv, post_niv;
    uint32_t kind;
    int32_t result;
};

_Static_assert(sizeof(struct event) == 40, "unexpected event padding");
static struct event events[524288];
static size_t used;

static uint64_t now(void) {
    struct timespec value;
    if (clock_gettime(CLOCK_MONOTONIC, &value) != 0) abort();
    return (uint64_t)value.tv_sec * 1000000000 + value.tv_nsec;
}

static void switches(uint32_t *voluntary, uint32_t *involuntary) {
    struct rusage usage;
    if (getrusage(RUSAGE_SELF, &usage) || usage.ru_nvcsw > UINT32_MAX || usage.ru_nivcsw > UINT32_MAX) abort();
    *voluntary = (uint32_t)usage.ru_nvcsw;
    *involuntary = (uint32_t)usage.ru_nivcsw;
}

static struct event *begin(enum kind kind) {
    if (used == sizeof events / sizeof events[0]) abort();
    struct event *e = &events[used++];
    e->kind = kind;
    switches(&e->pre_nv, &e->pre_niv);
    e->begin_ns = now();
    return e;
}

static int finish(struct event *e, int result) {
    int saved = errno;
    e->end_ns = now();
    switches(&e->post_nv, &e->post_niv);
    e->result = result < 0 ? -saved : result;
    errno = saved;
    return result;
}

int __real_fsync(int fd);

int __wrap_fsync(int fd) {
    // This writer opens only the WAL with O_APPEND. The other regular
    // file it syncs is the replacement manifest. Inspect before timing.
    struct stat status;
    int flags = fcntl(fd, F_GETFL);
    if (flags < 0 || fstat(fd, &status)) abort();
    if (!S_ISDIR(status.st_mode) && !S_ISREG(status.st_mode)) abort();
    enum kind kind = S_ISDIR(status.st_mode) ? DIRECTORY : flags & O_APPEND ? WAL : MANIFEST;
    struct event *e = begin(kind);
    return finish(e, __real_fsync(fd));
}

int __real_epoll_wait(int fd, struct epoll_event *ready, int capacity, int timeout);

int __wrap_epoll_wait(int fd, struct epoll_event *ready, int capacity, int timeout) {
    struct event *e = begin(WAIT);
    return finish(e, __real_epoll_wait(fd, ready, capacity, timeout));
}

static void emit(const void *source, size_t remaining) {
    const char *p = source;
    while (remaining) {
        ssize_t n = write(STDOUT_FILENO, p, remaining);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) abort();
        p += n;
        remaining -= n;
    }
}

__attribute__((destructor)) static void report(void) {
    uint32_t count = (uint32_t)used;
    emit("CST1", 4);
    emit(&count, sizeof count);
    emit(events, count * sizeof events[0]);
}
