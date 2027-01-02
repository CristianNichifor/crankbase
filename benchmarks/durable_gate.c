// SPDX-License-Identifier: Apache-2.0
// Test-only faults around one successful WAL rename and its watermark.
#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <signal.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

int __real_renameat(int source, const char *from, int target, const char *to);
int __real_fsync(int fd);
static int renamed, barriers;

static char fault(void) {
    const char *value = getenv("CB_DURABLE_FAULT");
    return value ? value[0] : 0;
}

int __wrap_renameat(int source, const char *from, int target, const char *to) {
    int publishing = renamed && !strcmp(to, "LIVE.DURABLE");
    if (publishing) {
        // core:dir replacement syncs names, then the writer syncs explicitly.
        if (barriers < 2) abort();
        if (fault() == 'M') {
            errno = EIO;
            return -1;
        }
    }
    int result = __real_renameat(source, from, target, to);
    if (!result && !strcmp(to, "LIVE.WAL")) {
        renamed = 1;
        barriers = 0;
        if (fault() == 'P') raise(SIGSTOP);
        if (fault() == 'K') raise(SIGKILL);
    }
    if (!result && publishing && fault() == 'A') raise(SIGKILL);
    return result;
}

int __wrap_fsync(int fd) {
    struct stat status;
    if (fstat(fd, &status)) abort();
    int directory = renamed && S_ISDIR(status.st_mode);
    if (directory && ((fault() == 'S' && barriers == 0) || (fault() == 'E' && barriers == 1))) {
        errno = EIO;
        return -1;
    }
    int result = __real_fsync(fd);
    if (!result && directory) ++barriers;
    return result;
}
