# SPDX-License-Identifier: Apache-2.0
"""Check compact Hybrid snapshots independently of the checkpoint writer and reader."""

import argparse
from pathlib import Path
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest

if __package__:
    from .test_hybrid import batch, manifest
    from .test_loader import contents
    from .test_store import MAX, checksum, pack
else:
    from test_hybrid import batch, manifest
    from test_loader import contents
    from test_store import MAX, checksum, pack


def checksummed(body):
    return body + pack([checksum(body)])


def image(head, rows):
    columns = b"".join(pack(values) for values in zip(*rows, strict=True))
    return checksummed(pack([0x31504348, 1]) + head + columns)


def live(rows):
    return b"".join(pack(row) for row in rows)


@unittest.skipUnless(__name__ == "__main__", "needs native Hybrid writer, checkpoint and restore")
class CompactCheckpoint(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.wal = self.root / "HYBRID.WAL"
        self.head = self.root / "HYBRID.MANIFEST"
        self.path = self.root / "HYBRID.CHECKPOINT"
        self.lock = self.root / "HYBRID.CHECKPOINT.WRITER"

    def invoke(self, program, output=None, data=b""):
        run = subprocess.run([program], cwd=self.root, input=data, capture_output=True, timeout=30)
        self.assertEqual(run.returncode, 1 if output is None else 0, run.stderr[:240])
        self.assertEqual(run.stdout, output or b"")

    def test_partial_and_full_pages_have_only_live_columns(self):
        rows = [tuple((i << 48) | (j << 32) | (i * 17 + j * 31 + 7) for j in range(1500))
                for i in range(256)]
        start = 0
        log = b""
        for end in (1, 17, 255, 256):
            with self.subTest(rows=end):
                reply = f"{end}\n".encode()
                packet = batch(end + 10, rows[start:end])
                log += packet
                self.invoke(hybrid, reply, packet)
                before = contents(self.wal), contents(self.head)
                self.invoke(checkpoint, reply)
                self.assertEqual(self.path.stat().st_size, 88 + end * 12000)
                self.assertEqual(self.path.read_bytes(),
                                 image(manifest(log, 1500, end, end + 10), rows[:end]))
                self.invoke(restore, live(rows[:end]))
                self.assertEqual((contents(self.wal), contents(self.head)), before)
                self.assertFalse(self.lock.exists())
                start = end

    def test_maximum_log_with_one_batch_per_row(self):
        rows = [(i,) * 1500 for i in range(256)]
        # Avoid making the fixture pay for hundreds of synchronous publications.
        log = b"".join(batch(i + 1, [row]) for i, row in enumerate(rows))
        self.assertEqual(len(log), 3_077_120)
        self.wal.write_bytes(log)
        self.head.write_bytes(manifest(log, 1500, 256, 256))
        self.invoke(checkpoint, b"256\n")
        self.assertEqual(self.path.stat().st_size, 3_072_088)
        self.invoke(restore, live(rows))

    def test_replacement_preserves_open_snapshot_and_retry_identity(self):
        first = [(MAX, 1, 0), (0, 1 << 63, 17)]
        second = [(1, 0, 5)]
        packet = batch(3, first)
        self.invoke(hybrid, b"2\n", packet)
        self.invoke(checkpoint, b"2\n")
        original = self.path.read_bytes()
        with self.path.open("rb") as pinned:
            self.invoke(hybrid, b"3\n", batch(5, second))
            self.invoke(restore, live(first))
            self.invoke(checkpoint, b"3\n")
            self.assertEqual(pinned.read(), original)
        updated = self.path.read_bytes()
        self.invoke(hybrid, b"3\n", packet)
        self.invoke(checkpoint, b"3\n")
        self.assertEqual(self.path.read_bytes(), updated)
        self.head.unlink()
        self.wal.unlink()
        self.invoke(restore, live(first + second))

    def test_independent_locks_and_uncommitted_suffix(self):
        rows = [(0,), (MAX,)]
        data = batch(9, rows)
        self.invoke(hybrid, b"2\n", data)
        # A writer may have already extended the file past the committed prefix.
        (self.root / "HYBRID.WRITER").write_bytes(b"busy")
        self.wal.write_bytes(data + batch(10, [(42,)]) + b"CBH")
        before = contents(self.wal)
        self.invoke(checkpoint, b"2\n")
        self.assertEqual(contents(self.wal), before)
        self.assertEqual(self.path.read_bytes(), image(manifest(data, 1, 2, 9), rows))
        self.lock.write_bytes(b"busy")
        saved = contents(self.path)
        self.invoke(checkpoint)
        self.assertEqual(self.lock.read_bytes(), b"busy")
        self.assertEqual(contents(self.path), saved)
        self.invoke(restore, live(rows))

    def test_bad_source_cannot_replace_last_good_checkpoint(self):
        self.invoke(checkpoint)
        self.assertFalse(self.path.exists())
        rows = [(11, 12)]
        data = batch(9, rows)
        self.invoke(hybrid, b"1\n", data)
        self.invoke(checkpoint, b"1\n")
        before = contents(self.path)
        head = self.head.read_bytes()
        for wal, header in ((b"", manifest(b"", 2, 0, 0)), (data[:-1], head),
                            (data[:-1] + b"x", head), (data, head[:-1]),
                            (data + data, manifest(data + data, 2, 2, 9))):
            with self.subTest(log_bytes=len(wal), manifest_bytes=len(header)):
                self.wal.write_bytes(wal)
                self.head.write_bytes(header)
                self.invoke(checkpoint)
                self.assertEqual(contents(self.path), before)
                self.assertFalse(self.lock.exists())
                self.invoke(restore, live(rows))

    def test_restore_rejects_bad_envelope_before_emitting_rows(self):
        rows = [(1, 2), (3, MAX)]
        head = manifest(batch(5, rows), 2, 2, 5)
        valid = image(head, rows)
        self.invoke(restore)
        self.path.write_bytes(valid)
        self.invoke(restore, live(rows))
        for invalid in (b"", valid[:87], valid[:-1], valid + b"x",
                        valid[:-1] + bytes([valid[-1] ^ 1]),
                        valid[:-9] + bytes([valid[-9] ^ 1]) + valid[-8:],
                        checksummed(valid[:-16]), checksummed(valid[:-8] + pack([0])),
                        checksummed(pack([0, 1]) + valid[16:-8]),
                        checksummed(pack([0x31504348, 2]) + valid[16:-8]),
                        image(head[:-1] + bytes([head[-1] ^ 1]), rows),
                        image(manifest(b"", 2, 0, 0), [])):
            with self.subTest(size=len(invalid), prefix=invalid[:16]):
                self.path.write_bytes(invalid)
                self.invoke(restore)
                self.assertEqual(self.path.read_bytes(), invalid)

    def test_restore_validates_dimensions_even_with_matching_checksums(self):
        # Both the outer digest and embedded manifest digest match the malformed fields.
        rows = [(1, 2), (3, 4)]
        head = manifest(batch(10, rows), 2, 2, 10)
        # Two strictly increasing nonzero batch IDs cannot end at one.
        chain = batch(1, rows[:1]) + batch(2, rows[1:])
        self.path.write_bytes(image(manifest(chain, 2, 2, 1), rows))
        self.invoke(restore)
        for offset, value in ((2, 51), (2, MAX), (3, 0), (3, 1501), (3, MAX),
                              (4, 0), (4, 257), (4, MAX), (5, 0)):
            with self.subTest(field=offset, value=value):
                fields = list(struct.unpack("<7Q", head[:56]))
                fields[offset] = value
                self.path.write_bytes(image(checksummed(pack(fields)), rows))
                self.invoke(restore)


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("hybrid", "checkpoint", "restore"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    hybrid, checkpoint, restore = args.hybrid.resolve(), args.checkpoint.resolve(), args.restore.resolve()
    native_main(argv=[__file__])
