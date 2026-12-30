# SPDX-License-Identifier: Apache-2.0
"""A second wide page cannot fit in a 4 MiB loader heap."""

from pathlib import Path
import subprocess
import sys
import tempfile

from test_loader import request
from test_store import ALL, FULL, expected


def check(loader, limited, reader):
    first = [tuple(range(1500))]
    second = [tuple(reversed(range(1500)))]
    with tempfile.TemporaryDirectory() as work:
        def run(binary, data, status, output):
            proc = subprocess.run([binary], cwd=work, input=data, capture_output=True, timeout=30)
            if proc.returncode != status or proc.stdout != output:
                raise ValueError(f"{binary} returned {proc.returncode}, {proc.stdout[:200]!r}")

        run(loader, request(1, first), 0, b"1\n")
        manifest = Path(work) / "MANIFEST"
        before = manifest.read_bytes()
        run(limited, request(2, second), 1, b"")
        if manifest.read_bytes() != before or (Path(work) / "WRITER").exists():
            raise ValueError("failed allocation changed the generation or stranded the lock")
        run(reader, ALL, 0, expected([first], FULL))
        run(loader, request(2, second), 0, b"2\n")
        run(reader, ALL, 0, expected([first, second], FULL))


if __name__ == "__main__":
    check(*(Path(arg).resolve() for arg in sys.argv[1:]))
