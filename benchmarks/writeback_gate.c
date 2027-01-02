// SPDX-License-Identifier: Apache-2.0
// Test-only Linux adapter for the optional Crank fs.writeback hint.
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

int __wrap_sync_file_range(int fd, off64_t offset, off64_t length, unsigned flags) {
    static unsigned calls;
    struct stat status;
    if (flags != SYNC_FILE_RANGE_WRITE || fstat(fd, &status) || !S_ISREG(status.st_mode)
        || offset < 0 || length <= 0 || offset + length != status.st_size) abort();
    int64_t trace[] = {offset, length};
    if (write(STDERR_FILENO, trace, sizeof trace) != sizeof trace) abort();
    ++calls;
    const char *fault = getenv("CB_HINT_FAULT");
    if (!fault) abort();
    if (!strcmp(fault, "unsupported")) {
        errno = EOPNOTSUPP;
        return -1;
    }
    if (!strcmp(fault, "error") && calls == 2) {
        errno = EIO;
        return -1;
    }
    if (!strcmp(fault, "interrupt") && calls == 1) {
        errno = EINTR;
        return -1;
    }
    return 0;
}
