# SPDX-License-Identifier: Apache-2.0
"""Exercise the public demo command with real native builds and psql on Linux."""

import os
from pathlib import Path
import pty
import subprocess
import sys
import tempfile


def demo(compiler, *arguments, commands=None):
    script = Path(__file__).with_name("pg_demo.py")
    with tempfile.TemporaryDirectory() as work:
        # A stale service and address must never redirect demo traffic.
        env = dict(os.environ, TMPDIR=work, PGHOSTADDR="127.0.0.2", PGSERVICE="unused-demo-service")
        master, terminal = pty.openpty()
        try:
            if commands:
                os.write(master, commands)
            with subprocess.Popen([sys.executable, script, "--compiler", compiler, *arguments], cwd=work,
                                  env=env, stdin=terminal if commands else subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as child:
                try:
                    output, error = child.communicate(timeout=120)
                except subprocess.TimeoutExpired:
                    child.terminate()
                    child.wait(timeout=15)
                    raise
        finally:
            os.close(master)
            os.close(terminal)
        if list(Path(work).iterdir()):
            raise RuntimeError("demo left files in the temporary directory")
        return child.returncode, output, error


def check(compiler):
    for query in ("\\conninfo", "SELECT c0 FROM data; SELECT c1 FROM data"):
        status, output, error = demo(compiler, "--query", query)
        if status != 2 or output or "one SELECT" not in error:
            raise RuntimeError(f"expected rejection of {query!r}, got {status} {output!r} {error!r}")

    status, output, error = demo(compiler, "--query", "SELECT SUM(c1) FROM data WHERE c0 >= 255;")
    if status or output != "3577\n":
        raise RuntimeError(f"unexpected single query result {status} {output!r} {error!r}")

    status, output, error = demo(compiler, "-c", "SELECT c3 FROM data LIMIT 1;")
    if status == 0 or output or "access denied" not in error:
        raise RuntimeError(f"expected a failed denied query, got {status} {output!r} {error!r}")

    status, output, error = demo(compiler, commands=b"\\conninfo\nSELECT COUNT(*) FROM data;\n\\q\n")
    if status or not all(item in output for item in ("127.0.0.1", "crankbase", "257")):
        raise RuntimeError(f"unexpected interactive result {status} {output!r} {error!r}")
    print("CrankBase demo passed with psql on loopback, SUM 3577, COUNT 257 and temporary files removed.")


if __name__ == "__main__":
    check(Path(sys.argv[1]).resolve())
