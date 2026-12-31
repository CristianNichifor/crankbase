# SPDX-License-Identifier: Apache-2.0
"""Check offline CBJ2 history export against original rows in assigned LSN order."""

import argparse
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest


@unittest.skipUnless(__name__ == "__main__", "needs native journal archive and rotation programs")
class JournalArchive(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cb-journal-archive-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = self.root / "store"
        self.store.mkdir()
        self.log = self.store / "JOURNAL"
        self.tail = self.store / "JOURNAL.NEXT"
        self.lock = self.store / "VERSIONS.WRITER"
        self.rows = [packet(63, 1, 1), packet(0, 1, 2), packet(63, 2, 3)]
        self.source = group(1, self.rows[:2]) + group(3, self.rows[2:])
        self.log.write_bytes(self.source)

    def verify(self, rows=None, *, status=3, program=None):
        before = fingerprints(self.store)
        result = subprocess.run([program or archive], cwd=self.root, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, status if rows is None else 0, result.stderr[:240])
        if rows is None:
            self.assertEqual(len(result.stdout), 0, "rejected history emitted a partial archive")
        else:
            expected = export(rows)
            if program == successor:
                expected = HEADER.pack(b"CBI1", WIDTH, 0, len(rows), 2) + expected[HEADER.size:]
            self.assertTrue(result.stdout == expected, "CBI1 export differs from input history")
        self.assertEqual(fingerprints(self.store), before)

    def checkpoint(self, count):
        result = subprocess.run([rotate], cwd=self.root, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr[:240])
        self.assertEqual(result.stdout, f"{count}\n".encode())
        self.assertFalse(self.log.exists())

    def test_multiple_pages_preserve_every_version_and_skip_padding(self):
        # The final group straddles the page boundary. Neither the checkpoint
        # nor the new tail may collapse repeated keys into latest values.
        rows = [packet((i * 19 + 1) % 64, i // 64 + 1, i + 1) for i in range(259)]
        rows[256] = rows[256][:-8] + b"\xff" * 8
        sealed = rows[:257]
        self.log.write_bytes(b"".join(group(i + 1, sealed[i:i + 63]) for i in range(0, 257, 63)))
        self.verify(sealed)
        self.checkpoint(257)
        self.verify(sealed)
        with self.tail.open("ab") as stream:
            stream.write(group(258, rows[257:]))
        self.verify(rows)

    def test_split_exports_are_distinct_contiguous_batches(self):
        for program in (prefix, successor):
            self.verify(program=program)
        self.checkpoint(3)
        self.verify(self.rows, program=prefix)
        self.verify(program=successor)
        updates = [packet(0, 2, 4), packet(63, 3, 5), packet(63, 4, 6)]
        with self.tail.open("ab") as stream:
            stream.write(group(4, updates[:2]) + group(6, updates[2:]))
        self.verify(self.rows, program=prefix)
        self.verify(updates, program=successor)
        self.verify(self.rows + updates)

    def test_preflight_even_when_only_the_last_group_is_invalid(self):
        for label, data in (("empty", b""), ("torn", self.source[:-1]),
                            ("footer", flip(self.source, len(self.source) - 1)),
                            ("sequence", self.source + group(5, [packet(0, 2, 5)])),
                            ("version", self.source + group(4, [packet(0, 3, 4)]))):
            with self.subTest(case=label):
                self.log.write_bytes(data)
                self.verify()

    def test_checkpoint_and_suffix_must_validate_before_output(self):
        self.checkpoint(3)
        tail = self.tail.read_bytes() + group(4, [packet(0, 2, 4)])
        self.tail.write_bytes(tail)
        self.verify(self.rows + [packet(0, 2, 4)])
        for path in (self.store / "CBJ2.MANIFEST", segment_path(self.store, 1),
                     sidecar_path(self.store, 1), self.tail):
            original = path.read_bytes()
            with self.subTest(file=path.name):
                path.write_bytes(flip(original, len(original) - 1))
                for program in (archive, prefix, successor):
                    self.verify(program=program)
                path.write_bytes(original)
        for label, data in (("torn", tail[:-1]), ("ancestry", flip(tail, 24)),
                            ("version", tail + group(5, [packet(63, 4, 5)]))):
            with self.subTest(case=label):
                self.tail.write_bytes(data)
                self.verify()

    def test_writer_lock_excludes_export_before_and_after_rotation(self):
        for rotated in (False, True):
            with self.subTest(rotated=rotated):
                if rotated:
                    self.checkpoint(3)
                self.lock.write_bytes(b"held")
                for program in (archive, prefix, successor):
                    self.verify(status=2, program=program)
                self.lock.unlink()
                self.verify(self.rows)


if __name__ == "__main__":
    from test_journal import flip
    from test_journal64 import group
    from test_rotation import fingerprints
    from test_selective import sidecar_path
    from test_store import segment_path
    from test_updates import HEADER, WIDTH, export, packet
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("rotate", type=Path)
    parser.add_argument("sealed", type=Path)
    parser.add_argument("tail", type=Path)
    args = parser.parse_args()
    archive, rotate, prefix, successor = (
        path.resolve() for path in (args.archive, args.rotate, args.sealed, args.tail)
    )
    native_main(argv=[__file__])
