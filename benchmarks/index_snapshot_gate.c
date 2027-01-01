// SPDX-License-Identifier: Apache-2.0
// Fault the one atomic PRIMARY.live replacement in indexed_current.
#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <signal.h>
#include <stdlib.h>
#include <string.h>

int __real_renameat(int from_dir, const char *from, int to_dir, const char *to);

int __wrap_renameat(int from_dir, const char *from, int to_dir, const char *to) {
    if (strcmp(to, "PRIMARY.live")) return __real_renameat(from_dir, from, to_dir, to);
    const char *fault = getenv("CB_INDEX_SNAPSHOT_FAULT");
    if (fault && !strcmp(fault, "E")) {
        errno = EIO;
        return -1;
    }
    int result = __real_renameat(from_dir, from, to_dir, to);
    if (result == 0 && fault && !strcmp(fault, "A")) raise(SIGKILL);
    return result;
}
