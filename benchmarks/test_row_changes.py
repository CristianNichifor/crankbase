# SPDX-License-Identifier: Apache-2.0
"""Check paged CDC against the exact committed Row transactions."""

import argparse
from pathlib import Path
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest

if __package__:
    from .reader_gate import pinned_reader
    from .test_row import MASK64, checksum, frame, word
    from .test_transactions import write
else:
    from reader_gate import pinned_reader
    from test_row import MASK64, checksum, frame, word
    from test_transactions import write


MAGIC = 0x31444352


def request(after=0, prefix=checksum(b""), limit=32, magic=MAGIC):
    body = struct.pack("<4Q", magic, after, prefix, limit)
    return body + word(checksum(body))


def response(frames, after=0, limit=32):
    end = min(after + limit, len(frames))
    data = b"".join(frames[after:end])
    body = struct.pack("<5Q", MAGIC, len(frames), end, checksum(b"".join(frames[:end])), len(data))
    return body + word(checksum(body + data)) + data


@unittest.skipUnless(__name__ == "__main__", "needs native Row transactions and changes")
class RowChanges(unittest.TestCase):
    def setUp(self):
        store = TemporaryDirectory()
        self.addCleanup(store.cleanup)
        self.root = Path(store.name)
        self.log = self.root / "ROW.WAL"
        self.head = self.root / "ROW.MANIFEST"

    def call(self, data, expected=b"", status=0, binary=None):
        result = subprocess.run([binary or changes], input=data, capture_output=True,
                                cwd=self.root, timeout=10)
        self.assertEqual((result.returncode, result.stdout), (status, expected), result.stderr)
        return result.stdout

    def seed(self, frames):
        # Independent Row format builder to exercise malformed but checksummed prefixes.
        data = b"".join(frames)
        body = struct.pack("<5Q", 0x314D4252, 1, len(data), len(frames), checksum(data))
        self.head.write_bytes(body + word(checksum(body)))
        self.log.write_bytes(data)

    def test_pinned_page_resume_retry_delete_and_conflict(self):
        first = [(i, i * 7, False) for i in range(16)]
        second = [(1, 0, True), (2, 0, False), (MASK64, MASK64, False)]
        frames = [frame(1024, 1, first), frame(3 * 1024 + 513, 2, second)]
        self.call(write(1, 0, first), b"1\n", binary=transaction)
        paused = self.root / "paused"
        wrapper = Path(__file__).with_name("pause_reader.c").resolve()
        subprocess.run(["clang", "-std=gnu11", "-O1", changes.with_name("module.c"), wrapper,
                        "-Wl,--wrap=read", "-lm", "-o", paused], check=True, timeout=180)
        with pinned_reader(paused, self.root, request(), response(frames[:1])):
            self.call(write(2, 0, second), status=2, binary=transaction)
            self.call(write(3, 1, second, True), b"2\n", binary=transaction)
            self.call(write(1, 0, first), b"1\n", binary=transaction)
        self.assertEqual(self.log.read_bytes(), b"".join(frames))
        page = self.call(request(limit=1), response(frames, limit=1))
        self.call(request(limit=1), page)
        cursor = struct.unpack_from("<2Q", page, 16)
        page = self.call(request(*cursor), response(frames, 1))
        self.call(request(*struct.unpack_from("<2Q", page, 16)), response(frames, 2))

    def test_empty_full_and_unpublished_suffix(self):
        self.seed([])
        self.call(request(), response([]))
        frames = [frame(i * 5, i, [(i % 128, i, False)]) for i in range(1, 257)]
        self.seed(frames)
        with self.log.open("ab") as log:
            log.write(frame(1300, 257, [(0, 1, False)])[:-1])
        before = self.log.read_bytes()
        cursor = (0, checksum(b""))
        for after in range(0, 257, 32):
            page = self.call(request(*cursor), response(frames, after))
            cursor = struct.unpack_from("<2Q", page, 16)
        self.assertEqual(self.log.read_bytes(), before)

    def test_changed_prefix_and_rollback_need_resnapshot(self):
        first = frame(1, 1, [(1, 2, False)])
        self.seed([first])
        cursor = request(1, checksum(first))
        self.call(cursor, response([first], 1))
        self.seed([frame(1, 1, [(1, 3, False)])])
        self.call(cursor, status=2)
        self.seed([])
        self.call(cursor, status=2)
        self.call(request(MASK64), status=2)
        self.call(request(0, 0), status=2)

    def test_invalid_requests_and_unavailable_store(self):
        self.call(request(), status=1)
        self.seed([])
        data = request()
        for bad in (data[:-1], data + b"x", data[:8] + word(1) + data[16:],
                    request(limit=0), request(limit=33), request(limit=MASK64), request(magic=0)):
            self.call(bad, status=1)
        self.log.unlink()
        self.call(data, status=1)

    def test_bad_later_frame_blocks_even_the_first_page(self):
        first = frame(5, 1, [(1, 9, False)])
        change = [(1, 1, False)]
        for bad in (frame(6, 3, change), frame(5, 2, change), frame(6, 2, change * 2),
                    frame(6, 2, change, checksum_delta=1)):
            self.seed([first, bad])
            self.call(request(limit=1), status=1)
        self.seed([first, frame(6, 2, change)])
        self.log.write_bytes(first + frame(6, 2, [(2, 1, False)]))
        self.call(request(limit=1), status=1)
        self.log.write_bytes(first)
        self.call(request(limit=1), status=1)
        self.seed([first])
        self.head.write_bytes(self.head.read_bytes()[:-1])
        self.call(request(), status=1)


if __name__ == "__main__":
    from unit_report import native_main
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("transaction", type=Path)
    parser.add_argument("changes", type=Path)
    args = parser.parse_args()
    transaction, changes = args.transaction.resolve(), args.changes.resolve()
    native_main(argv=[__file__])
