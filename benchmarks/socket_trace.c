// SPDX-License-Identifier: Apache-2.0
// Linux-only probe for a fresh, single-threaded CBJ2 writer on a fixed set
// of persistent connections. The timed workload contains no retries.
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

enum { PEERS = 64, REQUEST = 12020, CAPACITY = 4096 };

struct event {
    uint64_t key, version, sequence, high;
    uint64_t read_ns, full_read_ns, send_ns, reply_ns;
    uint64_t reads, sends;
};

struct peer {
    int fd;
    size_t received, sent;
    unsigned char prefix[36], reply[16];
    struct event pending;
};

_Static_assert(sizeof(struct event) == 80, "unexpected event padding");
static struct peer peers[PEERS];
static size_t connected;
static struct event events[CAPACITY];
static uint64_t syncs[CAPACITY][2];
static uint32_t replies, commits;

static uint64_t now(void) {
    struct timespec value;
    if (clock_gettime(CLOCK_MONOTONIC, &value) != 0) abort();
    return (uint64_t)value.tv_sec * 1000000000 + value.tv_nsec;
}

static struct peer *lookup(int fd) {
    for (size_t i = 0; i < connected; i++)
        if (peers[i].fd == fd) return &peers[i];
    if (connected == PEERS) abort();
    peers[connected].fd = fd;
    return &peers[connected++];
}

ssize_t __real_recv(int fd, void *data, size_t count, int flags);
ssize_t __real_send(int fd, const void *data, size_t count, int flags);
int __real_fsync(int fd);

ssize_t __wrap_recv(int fd, void *data, size_t count, int flags) {
    ssize_t n = __real_recv(fd, data, count, flags);
    if (n <= 0) return n;
    uint64_t end = now();
    struct peer *p = lookup(fd);
    if ((size_t)n > REQUEST - p->received) abort();
    if (!p->received) p->pending.read_ns = end;
    p->pending.reads++;
    if (p->received < sizeof p->prefix) {
        size_t left = sizeof p->prefix - p->received;
        memcpy(p->prefix + p->received, data, (size_t)n < left ? (size_t)n : left);
    }
    p->received += (size_t)n;
    if (p->received == REQUEST) {
        p->pending.full_read_ns = end;
        if (memcmp(p->prefix, "CBU1", 4)) abort();
        memcpy(&p->pending.key, p->prefix + 20, 8);
        memcpy(&p->pending.version, p->prefix + 28, 8);
    }
    return n;
}

ssize_t __wrap_send(int fd, const void *data, size_t count, int flags) {
    uint64_t begin = now();
    ssize_t n = __real_send(fd, data, count, flags);
    if (n <= 0) return n;
    uint64_t end = now();
    struct peer *p = lookup(fd);
    if (p->received != REQUEST || (size_t)n > sizeof p->reply - p->sent) abort();
    // Even the first fragment must follow a completed durability barrier.
    if (!commits || syncs[commits-1][0] < p->pending.full_read_ns) abort();
    memcpy(p->reply + p->sent, data, (size_t)n);
    p->sent += (size_t)n;
    p->pending.sends++;
    if (p->sent == sizeof p->reply) {
        if (replies == CAPACITY) abort();
        p->pending.send_ns = begin;
        p->pending.reply_ns = end;
        memcpy(&p->pending.sequence, p->reply, 8);
        memcpy(&p->pending.high, p->reply + 8, 8);
        events[replies++] = p->pending;
        *p = (struct peer){.fd = fd};
    }
    return n;
}

int __wrap_fsync(int fd) {
    if (!connected) return __real_fsync(fd); // Initial journal and directory syncs.
    int flags = fcntl(fd, F_GETFL);
    if (flags < 0 || !(flags & O_APPEND) || commits == CAPACITY) abort();
    uint64_t begin = now();
    int result = __real_fsync(fd);
    if (result == 0) {
        syncs[commits][1] = now();
        syncs[commits++][0] = begin;
    }
    return result;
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

// Report only after shutdown, outside the request/response window.
__attribute__((destructor)) static void report(void) {
    for (size_t i = 0; i < connected; i++)
        if (peers[i].received) abort();
    emit("CST2", 4);
    emit(&replies, sizeof replies);
    emit(&commits, sizeof commits);
    emit(events, replies * sizeof events[0]);
    emit(syncs, commits * sizeof syncs[0]);
}
