// SPDX-License-Identifier: Apache-2.0
// Linux CI only. Reject the first two peers at different configuration
// steps. Check the actual flags before the third peer can send SQL.
#include <errno.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <sys/socket.h>
#include <unistd.h>

extern int __real_setsockopt(int, int, int, const void *, socklen_t);
extern ssize_t __real_recv(int, void *, size_t, int);
static int failures;

int __wrap_setsockopt(int fd, int level, int name, const void *value, socklen_t size) {
    if ((!failures && level == IPPROTO_TCP && name == TCP_NODELAY) ||
        (failures == 1 && level == SOL_SOCKET && name == SO_KEEPALIVE)) {
        failures++;
        errno = EIO;
        return -1;
    }
    return __real_setsockopt(fd, level, name, value, size);
}

static void require_enabled(int fd, int level, int name) {
    int value = 0;
    socklen_t size = sizeof value;
    if (getsockopt(fd, level, name, &value, &size) || size != sizeof value || !value)
        _exit(80);
}

ssize_t __wrap_recv(int fd, void *data, size_t count, int flags) {
    if (failures != 2) _exit(81);
    require_enabled(fd, IPPROTO_TCP, TCP_NODELAY);
    require_enabled(fd, SOL_SOCKET, SO_KEEPALIVE);
    if (write(STDOUT_FILENO, "V", 1) != 1) _exit(82);
    return __real_recv(fd, data, count, flags);
}
