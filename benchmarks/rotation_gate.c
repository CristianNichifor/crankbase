// SPDX-License-Identifier: Apache-2.0
// Reuse the loader fault schedule. Trace reclamation of the old journal
// and rotation intent. Lock release stays out of scope.
#include "faults.c"
#include <string.h>

int __real_unlinkat(int dir, const char *path, int flags);

int __wrap_unlinkat(int dir, const char *path, int flags) {
    char operation;
    if (!strcmp(path, "JOURNAL")) operation = 'U';
    else if (!strcmp(path, "CBJ2.ROTATING")) operation = 'X';
    else return __real_unlinkat(dir, path, flags);
    char fault = event(operation);
    if (fault == 'E') return -1;
    int status = __real_unlinkat(dir, path, flags);
    if (fault == 'A' && status == 0) interrupt_process();
    return status;
}
