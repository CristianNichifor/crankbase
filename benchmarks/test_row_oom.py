# SPDX-License-Identifier: Apache-2.0
"""Check bounded row writer and reader behavior under a 16 KiB heap."""

import argparse
from pathlib import Path
import subprocess
import tempfile

from test_row import expected_output, frame, word


def run(binary, cwd, data, status, output):
    result = subprocess.run([str(binary)], cwd=cwd, input=data,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            check=False, timeout=30)
    if result.returncode != status or result.stdout != output:
        raise ValueError(
            f"{binary} returned {result.returncode}, stdout={result.stdout[:200]!r}, "
            f"stderr={result.stderr[:200]!r}"
        )


def state_bytes(root):
    return {
        name: (root / name).read_bytes() if (root / name).exists() else None
        for name in ("ROW.WAL", "ROW.MANIFEST")
    }


def check(writer, limited_writer, reader, limited_reader, limited_session=None):
    first_rows = [(7, 10, False)]
    second_rows = [(7, 20, False)]
    first = frame(1, 1, first_rows)
    second = frame(2, 2, second_rows)
    with tempfile.TemporaryDirectory(prefix="cb-row-oom-") as temporary:
        root = Path(temporary)
        def reject_group(payload):
            if limited_session is None:
                return
            prior = state_bytes(root)
            run(limited_session, root, word(len(payload)) + payload, 1, b"")
            if state_bytes(root) != prior or (root / "ROW.WRITER").exists():
                raise ValueError("failed session changed store or stranded the lock")

        reject_group(first + second)
        run(writer, root, first, 0, b"1\n")
        reject_group(second)
        before_append = state_bytes(root)

        # A low-memory append must fail before publishing any visible bytes.
        run(limited_writer, root, second, 1, b"")
        if state_bytes(root) != before_append:
            raise ValueError("failed append changed committed row bytes")
        if (root / "ROW.WRITER").exists():
            raise ValueError("failed append left the writer marker behind")

        # Retry with the ordinary writer, then repeat the exact committed frame.
        run(writer, root, second, 0, b"2\n")
        committed = state_bytes(root)
        reject_group(first + second)
        run(writer, root, second, 0, b"2\n")
        if state_bytes(root) != committed:
            raise ValueError("idempotent retry changed committed row bytes")

        # The bounded writer must also fail a retry without a partial response
        # or a stranded marker. A successful reader query sees the commit.
        run(limited_writer, root, second, 1, b"")
        if state_bytes(root) != committed or (root / "ROW.WRITER").exists():
            raise ValueError("failed retry changed state or left the writer marker")
        request = word(7) + word(2)
        expected = expected_output([first_rows, second_rows], 7, 2)
        run(limited_reader, root, request, 1, b"")
        if state_bytes(root) != committed or (root / "ROW.WRITER").exists():
            raise ValueError("failed lookup changed committed state or left the writer marker")
        run(reader, root, request, 0, expected)
        if state_bytes(root) != committed:
            raise ValueError("reader changed committed row bytes")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("writer", type=Path)
    parser.add_argument("limited_writer", type=Path)
    parser.add_argument("reader", type=Path)
    parser.add_argument("limited_reader", type=Path)
    parser.add_argument("--limited-session", type=Path)
    args = parser.parse_args()
    check(*(path.resolve() for path in (
        args.writer, args.limited_writer, args.reader, args.limited_reader
    )), limited_session=args.limited_session.resolve() if args.limited_session else None)
