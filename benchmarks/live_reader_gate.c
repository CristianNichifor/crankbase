// SPDX-License-Identifier: Apache-2.0
// Test-only Linux process stops. The fixture resumes each child with SIGCONT.
#define _POSIX_C_SOURCE 200809L
#include <fcntl.h>
#include <signal.h>
#include <stdlib.h>
#include <string.h>

#ifdef READER
int __real_openat(int dir, const char *path, int flags, ...);

int __wrap_openat(int dir, const char *path, int flags, ...) {
    static unsigned opens;
    if ((flags & O_ACCMODE) != O_RDONLY || (flags & (O_CREAT | O_TRUNC))) abort();
    int fd = __real_openat(dir, path, flags);
    // First open validates startup. Stop with the first statement's old
    // descriptor pinned before the runtime can ask for its size or bytes.
    if (fd >= 0 && !strcmp(path, "LIVE.WAL") && ++opens == 2) raise(SIGSTOP);
    return fd;
}

int __wrap_fsync(int fd) {
    (void)fd;
    abort();
}
#else
int __real_renameat(int source, const char *from, int target, const char *to);

int __wrap_renameat(int source, const char *from, int target, const char *to) {
    int status = __real_renameat(source, from, target, to);
    // The new inode is visible. The final directory barrier and ACK
    // cannot have run yet because renameat hasn't returned to the writer.
    if (!status && !strcmp(to, "LIVE.WAL")) raise(SIGSTOP);
    return status;
}
#endif
