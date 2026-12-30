# SPDX-License-Identifier: Apache-2.0
"""Pause a test-linked reader after it opens a manifest and verify its reply."""

from contextlib import contextmanager
import os
import select
import subprocess


@contextmanager
def pinned_reader(binary, folder, request, answer):
    gate, release = os.pipe()
    with os.fdopen(gate, "rb") as control, os.fdopen(release, "wb", buffering=0) as go:
        with subprocess.Popen([binary], cwd=folder, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, pass_fds=(control.fileno(),),
                              env={**os.environ, "CB_TEST_GATE": str(gate)}) as reader:
            try:
                reader.stdin.write(request)
                reader.stdin.close()
                reader.stdin = None
                if not select.select([reader.stderr], [], [], 30)[0] or reader.stderr.read(1) != b"P":
                    raise RuntimeError("reader did not reach manifest read")
                yield
                go.write(b"R")
                data, error = reader.communicate(timeout=1800)
                if reader.returncode or data != answer:
                    raise RuntimeError(f"pinned reader diverged: {data!r}, {error[:240]!r}")
            finally:
                if reader.poll() is None:
                    reader.kill()
                    reader.wait()
