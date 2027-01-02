// SPDX-License-Identifier: Apache-2.0
// Test-only Linux gates at the first journal handoff and checkpoint.
// A fresh writer publishes ACTIVE once for startup and once at cutover.
#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <fcntl.h>
#include <sys/stat.h>
#include <sys/socket.h>
#include <signal.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

int __real_fsync(int fd);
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

static int published_store;

int __wrap_renameat(int from_dir, const char *from, int to_dir, const char *to) {
    static unsigned published;
    char fault = 0;
    if (!strcmp(to, "store") && !strcmp(from, "pending")) fault = gate('D');
    if (!strcmp(to, "LIVE.BASE")) fault = gate('A');
    if (!strcmp(to, "LIVE.CUTOVER")) fault = gate('H');
    if (!strcmp(to, "LIVE.S0")) fault = gate('V');
    if (!strcmp(to, "LIVE.WAL")) fault = gate('L');
    if (!strcmp(to, "ACTIVE")) {
        ++published;
        if (published == 2) fault = gate('C');
        if (published == 17) fault = gate('R');
    }
    if (!strcmp(to, "PIN.00")) fault = gate('N');
    if (!strcmp(to, "m0000000000000001")) fault = gate('M');
    if (fault == 'E') return -1;
    int result = __real_renameat(from_dir, from, to_dir, to);
    if (!result && !strcmp(to, "store") && !strcmp(from, "pending")) published_store = 1;
    return finish(fault, result);
}

int __wrap_unlinkat(int dir, const char *path, int flags) {
    char fault = !strcmp(path, "j0000000000000001") ? gate('U') : 0;
    if (fault == 'E') return -1;
    return finish(fault, __real_unlinkat(dir, path, flags));
}

// The exporter may reuse the segment descriptor for the index or
// manifest. Track the segment identity before tracing its barriers.
static struct stat segment;
static int trace_segment;

ssize_t __wrap_write(int fd, const void *buf, size_t count) {
    // Pin a deterministic point before the first page reaches disk.
    if (fd > STDERR_FILENO && count == 80 && !memcmp(buf, "CBS1", 4)) {
        if (getenv("CB_SEGMENT_TRACE")) {
            if (fstat(fd, &segment)) abort();
            trace_segment = 1;
        }
        char fault = gate('W');
        if (fault == 'E') return -1;
        if (fault == 'T') {
            if (__real_write(fd, buf, count / 2) != (ssize_t)(count / 2)) abort();
            raise(SIGKILL);
        }
    }
    return __real_write(fd, buf, count);
}

int __wrap_fsync(int fd) {
    // The writer opens only journals in append mode. Ignore the initial
    // empty file, directory barriers and metadata replacement files.
    struct stat status;
    int flags = fcntl(fd, F_GETFL);
    if (flags < 0 || fstat(fd, &status) != 0) abort();
    if (published_store && S_ISDIR(status.st_mode) && gate('Y') == 'E') return -1;
    if ((flags & O_APPEND) && S_ISREG(status.st_mode) && status.st_size > 0) {
        // Indexed startup re-syncs the existing WAL before admitting peers.
        static unsigned append_syncs;
        ++append_syncs;
        if ((!getenv("CB_SKIP_RECOVERY_SYNC") || append_syncs > 1) && gate('S') == 'E') return -1;
    }
    if (trace_segment && status.st_dev == segment.st_dev && status.st_ino == segment.st_ino) {
        static unsigned number;
        // The small fixture has at most six barriers, plus one cleanup
        // barrier on a failed intermediate sync. Faults use a 1-based index.
        if (++number > 9) abort();
        int64_t offset = status.st_size;
        if (__real_write(STDERR_FILENO, &offset, sizeof offset) != sizeof offset) abort();
        char fault = gate('0' + number);
        if (fault == 'E') return -1;
        return finish(fault, __real_fsync(fd));
    }
    return __real_fsync(fd);
}

// Hold the first four-key snapshot after its header until another peer
// receives Busy. This works independently of the host TCP buffer sizes.
ssize_t __real_send(int fd, const void *buf, size_t count, int flags);
ssize_t __wrap_send(int fd, const void *buf, size_t count, int flags) {
    static int held = -1;
    static const unsigned char busy[8] = {65};
    if (held == -1 && count == 16 + 4 * 12020 && getenv("CB_HOLD_VIEW")) {
        held = fd;
        return __real_send(fd, buf, 16, flags);
    }
    if (held == fd) {
        errno = EAGAIN;
        return -1;
    }
    if (held >= 0 && count == 16 && !memcmp(buf, busy, sizeof busy)) held = -2;
    return __real_send(fd, buf, count, flags);
}
