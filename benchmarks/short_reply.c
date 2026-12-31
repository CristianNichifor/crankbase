// SPDX-License-Identifier: Apache-2.0
// Test-only Linux link wrapper for the single-threaded Hybrid writer.
#include <errno.h>
#include <stdlib.h>
#include <sys/socket.h>
#include <unistd.h>

ssize_t __real_send(int fd, const void *buf, size_t count, int flags);

ssize_t __wrap_send(int fd, const void *buf, size_t count, int flags) {
    static unsigned calls;
    if (calls++ % 3 == 0) {
        if (write(STDERR_FILENO, "B", 1) != 1) abort();
        errno = EAGAIN;
        return -1;
    }
    ssize_t sent = __real_send(fd, buf, count > 3 ? 3 : count, flags);
    if (sent > 0 && (size_t)sent < count && write(STDERR_FILENO, "S", 1) != 1) abort();
    return sent;
}
