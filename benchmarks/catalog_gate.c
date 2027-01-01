// SPDX-License-Identifier: Apache-2.0
// Inject failures and process death at catalog publication boundaries.
#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <signal.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

int __real_renameat(int from_dir, const char *from, int to_dir, const char *to);
int __real_fsync(int fd);
static int did_rename;

static void die(void) {
    raise(SIGKILL);
    abort();
}

int __wrap_renameat(int from_dir, const char *from, int to_dir, const char *to) {
    const char *fault = getenv("CB_CATALOG_FAULT");
    if (fault && !strcmp(fault, "K1")) die();
    if (fault && !strcmp(fault, "R1")) {
        errno = EIO;
        return -1;
    }
    int status = __real_renameat(from_dir, from, to_dir, to);
    if (status == 0) did_rename = 1;
    if (status == 0 && fault && !strcmp(fault, "A1")) die();
    return status;
}

int __wrap_fsync(int fd) {
    const char *fault = getenv("CB_CATALOG_FAULT");
    struct stat info;
    if (fault && fstat(fd, &info) == 0 &&
        ((!strcmp(fault, "D1") && did_rename && S_ISDIR(info.st_mode)) ||
         (!strcmp(fault, "D0") && S_ISDIR(info.st_mode)) ||
         (!strcmp(fault, "F1") && S_ISREG(info.st_mode)))) {
        errno = EIO;
        return -1;
    }
    return __real_fsync(fd);
}
