// SPDX-License-Identifier: Apache-2.0
// Observe Linux socket inheritance before handing the connection to Crank.
#define _GNU_SOURCE
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <stdlib.h>
#include <sys/socket.h>
#include <unistd.h>

int __real_accept4(int listener, struct sockaddr *address, socklen_t *length, int flags);

static void enabled(int fd, int level, int option) {
    int value;
    socklen_t size = sizeof value;
    if (getsockopt(fd, level, option, &value, &size) || size != sizeof value || value != 1) abort();
}

int __wrap_accept4(int listener, struct sockaddr *address, socklen_t *length, int flags) {
    int peer = __real_accept4(listener, address, length, flags);
    if (peer >= 0) {
        enabled(peer, IPPROTO_TCP, TCP_NODELAY);
        enabled(peer, SOL_SOCKET, SO_KEEPALIVE);
        if (write(STDERR_FILENO, "+", 1) != 1) abort();
    }
    return peer;
}
