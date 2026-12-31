// SPDX-License-Identifier: Apache-2.0
// Test-only Linux control for accepted Hybrid sockets. Both builds perform
// the same checks before the runtime can read a request from a new peer.
#define _GNU_SOURCE
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <stdlib.h>
#include <sys/socket.h>
#include <unistd.h>

#ifndef CB_NODELAY
#error "Choose the accepted socket policy explicitly"
#endif
_Static_assert(CB_NODELAY == 0 || CB_NODELAY == 1, "invalid TCP_NODELAY policy");

int __real_accept4(int listener, struct sockaddr *address, socklen_t *length, int flags);

static int nodelay(int socket) {
    int value;
    socklen_t size = sizeof value;
    if (getsockopt(socket, IPPROTO_TCP, TCP_NODELAY, &value, &size) || size != sizeof value) abort();
    return value;
}

int __wrap_accept4(int listener, struct sockaddr *address, socklen_t *length, int flags) {
    int peer = __real_accept4(listener, address, length, flags);
    if (peer < 0) return peer;

    // Fail on a change to the inherited default. Record exactly one verified
    // value per successful accept so replay also catches a bypassed wrapper.
    const int enabled = CB_NODELAY;
    if (nodelay(peer) != 0 || setsockopt(peer, IPPROTO_TCP, TCP_NODELAY, &enabled, sizeof enabled)) abort();
    int actual = nodelay(peer);
    if (actual != enabled) abort();
    char marker = '0' + actual;
    if (write(STDERR_FILENO, &marker, 1) != 1) abort();
    return peer;
}
