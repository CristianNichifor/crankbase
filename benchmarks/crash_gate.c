// SPDX-License-Identifier: Apache-2.0
// Linux test builds only. Interrupt a real file write strictly before
// publication. Never link this wrapper into the measured release server.
#define _POSIX_C_SOURCE 200809L
#include <signal.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

ssize_t __real_write(int fd, const void *buf, size_t count);

ssize_t __wrap_write(int fd, const void *buf, size_t count) {
    static unsigned wide_rows;
    if (fd > STDERR_FILENO && count >= 80) {
        int group = count >= 160 && count % 80 == 0 && !memcmp(buf, "CBW1", 4);
        int wide = count == 12020 && !memcmp(buf, "CBH1", 4) && ++wide_rows == 17;
        int snapshot = !memcmp(buf, "HCP1", 4);
        if (group || wide || snapshot) {
            // Half plus one byte tears a frame even for an even-sized group.
            size_t torn = count / 2 + 1;
            uint64_t length = count;
            if (__real_write(fd, buf, torn) != (ssize_t)torn) abort();
            if (__real_write(STDERR_FILENO, &length, sizeof(length)) != sizeof(length)) abort();
            raise(SIGSTOP);
            abort();  // Only SIGKILL is expected after the parent observes the gate.
        }
    }
    return __real_write(fd, buf, count);
}
