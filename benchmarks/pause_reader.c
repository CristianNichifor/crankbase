// SPDX-License-Identifier: Apache-2.0
// Test link only. Stop after the reader opens the manifest and before it
// consumes the first byte. The parent releases us after replacing the name.
#include <stdlib.h>
#include <unistd.h>

ssize_t __real_read(int fd, void *data, size_t count);

ssize_t __wrap_read(int fd, void *data, size_t count) {
    static int paused;
    if (fd > STDERR_FILENO && !paused) {
        paused = 1;
        const char *gate = getenv("CB_TEST_GATE");
        char token;
        if (!gate || write(STDERR_FILENO, "P", 1) != 1 ||
            __real_read(atoi(gate), &token, 1) != 1 || token != 'R') abort();
    }
    return __real_read(fd, data, count);
}
