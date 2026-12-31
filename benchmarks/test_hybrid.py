# SPDX-License-Identifier: Apache-2.0
"""Exercise the bounded Hybrid tail in fresh processes and seal it into Column."""

import argparse
from pathlib import Path
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest

if __package__:
    from .test_loader import HEADER, contents, request
    from .test_store import FULL, MAX, checksum, expected
else:
    from test_loader import HEADER, contents, request
    from test_store import FULL, MAX, checksum, expected


def batch(batch_id, rows):
    return b"CBH1" + request(batch_id, rows)[4:]


def manifest(log, width, count, last):
    fields = struct.pack("<7Q", 0x314D4843, 1, len(log), width, count, last, checksum(log))
    return fields + struct.pack("<Q", checksum(fields))


def snapshot(folder):
    return {path.name: contents(path) for path in folder.iterdir()}


@unittest.skipUnless(__name__ == "__main__", "needs native Hybrid and Column programs")
class HybridTail(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.wal = self.root / "HYBRID.WAL"
        self.head = self.root / "HYBRID.MANIFEST"
        self.lock = self.root / "HYBRID.WRITER"

    def invoke(self, program, data=b"", result=None, folder=None):
        run = subprocess.run([program], cwd=folder or self.root, input=data,
                             capture_output=True, timeout=30)
        self.assertEqual(run.returncode, 1 if result is None else 0, run.stderr[:240])
        self.assertEqual(run.stdout, result or b"")
        return run.stdout

    def unchanged(self, data, result=None):
        before = snapshot(self.root)
        self.invoke(writer, data, result)
        self.assertEqual(snapshot(self.root), before)

    def test_wide_tail_seals_once(self):
        rows = [tuple((17 * i + 31 * col + 7) % 1024 for col in range(1500)) for i in range(256)]
        start = 0
        log = b""
        for number, end in enumerate((1, 17, 255, 256), 1):
            data = batch(end + 10, rows[start:end])
            self.invoke(writer, data, f"{end}\n".encode())
            log += data
            self.assertEqual(self.wal.read_bytes(), log)
            self.assertEqual(self.head.read_bytes(), manifest(log, 1500, end, end + 10))
            self.assertEqual(self.wal.stat().st_size, end * 12000 + HEADER.size * number)
            self.invoke(hotreader, result=request(1, rows[:end])[HEADER.size:])
            if end < 256:
                self.invoke(seal)
            start = end

        self.unchanged(batch(11, rows[:1]), b"256\n")
        self.unchanged(batch(266, rows[-1:]), b"256\n")
        self.unchanged(batch(267, rows[:1]))
        before = snapshot(self.root)
        with TemporaryDirectory() as directory:
            column = Path(directory)
            # A lost acknowledgement permits re-export and retry without
            # creating a second immutable segment or deleting the hot tail.
            for attempt in range(2):
                exported = self.invoke(seal, result=b"CBI1" + request(266, rows)[4:])
                self.invoke(loader, exported, b"1\n", column)
                if attempt == 0:
                    first = snapshot(column)
                    self.assertIn("c0000000000000001", first)
                else:
                    self.assertEqual(snapshot(column), first)
                for projection in (FULL, 0, 1499):
                    self.invoke(reader, struct.pack("<H", projection),
                                expected([rows], projection), column)
        self.assertEqual(snapshot(self.root), before)

    def test_malformed_request_does_not_initialize_store(self):
        data = batch(1, [(1,)])
        for bad in (b"", data[:HEADER.size - 1], data[:-1], data + b"x", b"CBH2" + data[4:],
                    HEADER.pack(b"CBH1", 0, 0, 1, 1), HEADER.pack(b"CBH1", 1, 0, 0, 1),
                    HEADER.pack(b"CBH1", 1, 1, 1, 1) + data[HEADER.size:], batch(0, [(1,)]),
                    batch(1, [(1,) * 1501]), batch(1, [(1,)] * 257)):
            with self.subTest(header=bad[:HEADER.size], length=len(bad)):
                self.unchanged(bad)

    def test_batch_conflicts_and_writer_exclusion(self):
        a = batch(10, [(MAX,), (1 << 63,)])
        b = batch(20, [(73,)])
        self.invoke(writer, a, b"2\n")
        self.lock.write_bytes(b"busy")
        self.unchanged(b)
        self.invoke(hotreader, result=a[HEADER.size:])
        self.lock.unlink()
        self.invoke(writer, b, b"3\n")
        self.unchanged(a, b"3\n")
        for bad in (batch(10, [(MAX,), (7,)]), batch(10, [(MAX,)]),
                    batch(15, [(1,)]), batch(21, [(1, 2)]), batch(21, [(1,)] * 254),
                    a[:-1], a + b"x"):
            self.unchanged(bad)
        self.invoke(hotreader, result=a[HEADER.size:] + b[HEADER.size:])

    def test_uncommitted_suffix_is_not_replayed(self):
        a = batch(4, [(1, 2)])
        b = batch(9, [(3, 4)])
        self.invoke(writer, a, b"1\n")
        # A complete uncommitted frame plus a torn one must both disappear.
        self.wal.write_bytes(a + batch(7, [(5, 6)]) + b[:-1])
        self.invoke(hotreader, result=a[HEADER.size:])
        self.invoke(writer, b, b"2\n")
        self.assertEqual(self.wal.read_bytes(), a + b)
        self.invoke(hotreader, result=a[HEADER.size:] + b[HEADER.size:])

    def test_oom_during_prefix_recovery(self):
        if limited is None:
            self.skipTest("requires --limited with a 1 MiB Hybrid writer")
        row = tuple(range(1500))
        first = batch(1, [row])
        middle = batch(2, [row] * 254)
        last = batch(3, [row])
        # The request fits the smaller heap. Recovering 255 prior rows does not.
        self.invoke(limited, first, b"1\n")
        self.invoke(writer, middle, b"255\n")
        before = snapshot(self.root)
        self.invoke(limited, last)
        self.assertFalse(self.lock.exists())
        self.assertEqual(snapshot(self.root), before)
        self.invoke(hotreader, result=first[HEADER.size:] * 255)
        self.invoke(writer, last, b"256\n")
        self.assertEqual(self.wal.read_bytes(), first + middle + last)
        self.invoke(hotreader, result=first[HEADER.size:] * 256)

    def test_replay_at_maximum_log_size(self):
        # Exercise 256 separate headers without 256 filesystem sync cycles.
        frames = [batch(i + 1, [(i,) * 1500]) for i in range(256)]
        log = b"".join(frames)
        self.assertEqual(len(log), 3_077_120)
        self.wal.write_bytes(log)
        self.head.write_bytes(manifest(log, 1500, 256, 256))
        self.invoke(hotreader, result=b"".join(frame[HEADER.size:] for frame in frames))
        self.unchanged(frames[127], b"256\n")
        self.unchanged(batch(257, [(1,) * 1500]))

    def test_checksums_alone_do_not_establish_a_valid_prefix(self):
        a = batch(21, [(1,)])
        b = batch(22, [(2,)])
        for log, count, last in ((a + a, 2, 21), (a + b, 2, 23), (a + b, 1, 21),
                                 (a + b"BAD!" + b[4:], 2, 22)):
            with self.subTest(count=count, last=last):
                self.wal.write_bytes(log)
                self.head.write_bytes(manifest(log, 1, count, last))
                self.invoke(hotreader)
                self.unchanged(a)

    def test_bad_committed_bytes_never_escape(self):
        a = batch(11, [(1,)])
        b = batch(12, [(2,)] * 255)
        self.invoke(writer, a, b"1\n")
        self.invoke(writer, b, b"256\n")
        for path in (self.head, self.wal):
            original = path.read_bytes()
            # Damage at the last byte also rules out streaming unverified
            # rows to a downstream loader before validating the full prefix.
            cases = [None, b"", original[:-1], original[:-1] + bytes([original[-1] ^ 1])]
            if path == self.head:
                cases.append(original + b"x")
            for damaged in cases:
                with self.subTest(path=path.name, size=None if damaged is None else len(damaged)):
                    if damaged is None:
                        path.unlink()
                    else:
                        path.write_bytes(damaged)
                    self.invoke(hotreader)
                    self.invoke(seal)
                    self.unchanged(a)
                    path.write_bytes(original)
        self.invoke(hotreader, result=a[HEADER.size:] + b[HEADER.size:])


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    programs = ("writer", "hotreader", "seal", "loader", "reader")
    for name in programs:
        parser.add_argument(name, type=Path)
    parser.add_argument("--limited", type=Path, help="Hybrid writer built with a 1 MiB heap")
    args = parser.parse_args()
    limited = args.limited.resolve() if args.limited else None
    writer, hotreader, seal, loader, reader = (getattr(args, name).resolve() for name in programs)
    native_main(argv=[__file__])
