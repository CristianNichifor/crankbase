// SPDX-License-Identifier: Apache-2.0
// Test-only, one offline copy per process. Observe file and directory barriers
// independently of the Crank storage implementation.
#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <signal.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

int __real_renameat(int from_dir, const char *from, int to_dir, const char *to);
int __real_fsync(int fd);

static unsigned files;
static int published;

static void mark(char event) {
    if (write(STDERR_FILENO, &event, 1) != 1) abort();
}

static char before(char event) {
    mark(event);
    const char *fault = getenv("CB_BACKUP_FAULT");
    if (!fault || *fault != event) return 0;
    if (fault[1] == 'B') raise(SIGKILL);
    if (fault[1] == 'E') errno = EIO;
    return fault[1];
}

static int after(char action, int result) {
    if (action == 'A' && result == 0) {
        mark('+');
        raise(SIGKILL);
    }
    return result;
}

int __wrap_fsync(int fd) {
    struct stat status;
    if (fstat(fd, &status)) abort();
    char event = S_ISDIR(status.st_mode) ? (published ? 'D' : 'S') : (files++ ? 'H' : 'W');
    char action = before(event);
    if (action == 'E') return -1;
    return after(action, __real_fsync(fd));
}

int __wrap_renameat(int from_dir, const char *from, int to_dir, const char *to) {
    if (strcmp(from, "ANCHORED.STAGE")) return __real_renameat(from_dir, from, to_dir, to);
    char action = before('P');
    if (action == 'E') return -1;
    int result = __real_renameat(from_dir, from, to_dir, to);
    if (!result) published = 1;
    return after(action, result);
}
