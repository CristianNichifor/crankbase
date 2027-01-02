// SPDX-License-Identifier: Apache-2.0
// Fault PAGE or PAGES replacement before and after the atomic rename boundary.
#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <signal.h>
#include <stdlib.h>
#include <string.h>

int __real_renameat(int from_dir, const char *from, int to_dir, const char *to);

static void die(void) {
    raise(SIGKILL);
    abort();
}

int __wrap_renameat(int from_dir, const char *from, int to_dir, const char *to) {
    const char *fault = getenv("CB_TYPED_PAGE_FAULT");
    if ((strcmp(to, "PAGE") != 0 && strcmp(to, "PAGES") != 0) || !fault || !*fault) {
        return __real_renameat(from_dir, from, to_dir, to);
    }
    if (strcmp(fault, "R") == 0) {
        errno = EIO;
        return -1;
    }
    if (strcmp(fault, "K0") == 0) die();
    int status = __real_renameat(from_dir, from, to_dir, to);
    if (status == 0 && strcmp(fault, "K1") == 0) die();
    return status;
}
