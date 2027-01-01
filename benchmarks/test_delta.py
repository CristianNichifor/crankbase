# SPDX-License-Identifier: Apache-2.0
"""Independent byte oracle for experimental CBD1 sparse updates."""

import argparse
import os
from pathlib import Path
import random
import signal
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest

if __package__:
    from .test_journal import crc32c, flip
    from .word_oracle import xxh64
else:
    from test_journal import crc32c, flip
    from word_oracle import xxh64


def request(key, base, *changes):
    return struct.pack("<4sHHQ", b"CDU1", key, len(changes), base) + b"".join(
        struct.pack("<IQ", col, val) for col, val in changes)


def record(sequence, patch):
    body = struct.pack("<Q", sequence) + patch
    data = struct.pack("<4sI", b"CBD1", crc32c(body[:24])) + body
    return data + struct.pack("<Q", xxh64(data))


def ack(sequence, high):
    return struct.pack("<QQ", sequence, high)


def snapshot(history):
    rows = {}
    for seq, (key, changes) in enumerate(history, 1):
        _, row = rows.setdefault(key, (0, [key] + [0] * 1499))
        row[1] += 1
        for column, value in changes:
            row[column] = value
        rows[key] = (seq, row)
    return b"".join(struct.pack("<4sHHIQ1500Q", b"CBU1", 1500, 0, 1, seq, *row)
                    for key, (seq, row) in sorted(rows.items()))


FIRST = request(63, 0, (1499, 2**64 - 1))
SECOND = request(63, 1, (2, 33), (701, 44))


@unittest.skipUnless(__name__ == "__main__", "needs native delta trial and Linux fault gate")
class SparseUpdates(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.log = self.root / "DELTA.WAL"
        self.lock = self.root / "DELTA.WRITER"

    def invoke(self, patch, *, fault=None):
        return subprocess.run([trial if fault is None else gate], cwd=self.root, input=patch,
                              capture_output=True, timeout=30, env={**os.environ, "CB_TEST_FAULT": fault or ""})

    def check(self, patch, expected=None):
        result = self.invoke(patch)
        self.assertEqual(result.returncode, int(expected is None), result.stderr[:240])
        self.assertTrue(result.stdout == (expected or b""), "unexpected output or acknowledgement")

    def test_seeded_interleaved_updates_and_reconstruction(self):
        self.check(b"", b"")
        self.assertFalse(self.log.exists())
        history, versions, latest, journal = [], {}, {}, bytearray()
        rng = random.Random(801)
        for seq in range(1, 41):
            key = rng.choice((0, 1, 31, 63))
            columns = sorted(rng.sample(range(2, 1500), rng.choice((1, 2, 5, 33))))
            changes = [(col, rng.getrandbits(64)) for col in columns]
            base = versions.get(key, 0)
            patch = request(key, base, *changes)
            history.append((key, changes))
            journal.extend(record(seq, patch))
            self.check(patch, ack(seq, seq))
            versions[key] = base + 1
            latest[key] = (seq, patch)
            self.assertEqual(self.log.read_bytes(), journal)
            if seq % 10 == 0:
                self.check(b"", snapshot(history))
        for seq, patch in latest.values():
            self.check(patch, ack(seq, len(history)))
        self.assertEqual(self.log.read_bytes(), journal)

    def test_maximum_width_and_full_replacement(self):
        changes = [(i, i * 19) for i in range(2, 1500)]
        patch = request(0, 0, *changes)
        self.check(patch, ack(1, 1))
        self.check(patch, ack(1, 1))
        self.assertEqual(self.log.read_bytes(), record(1, patch))
        self.check(b"", snapshot([(0, changes)]))
        self.check(patch + b"\x00")
        self.assertEqual(len(record(1, FIRST)), 52)

    def test_bad_shape_wrong_base_and_stale_or_different_retries(self):
        self.check(FIRST, ack(1, 1))
        previous = self.log.read_bytes()
        for bad in (FIRST[:-1], FIRST + b"?", flip(FIRST, 0), request(63, 1), request(64, 0, (2, 5)),
                    request(63, 2, (2, 3)), request(63, 2**64 - 1, (2, 3)), request(0, 1, (2, 3)),
                    request(63, 1, (2, 5), (2, 6)), request(63, 1, (44, 1), (12, 0)),
                    request(63, 1, (0, 0)), request(63, 1, (1, 0)), request(63, 1, (1500, 0)),
                    request(63, 1, (2**32 - 1, 0)), request(63, 0, (1499, 44)),
                    # The resulting full row would be identical, but the pair set differs.
                    request(63, 0, (2, 0), (1499, 2**64 - 1))):
            with self.subTest(patch=bad):
                self.check(bad)
                self.assertEqual(self.log.read_bytes(), previous)
        self.check(SECOND, ack(2, 2))
        self.check(FIRST)
        self.assertEqual(self.log.read_bytes(), previous + record(2, SECOND))

    def test_every_torn_suffix_is_only_extended_from_matching_bytes(self):
        first, second = record(1, FIRST), record(2, SECOND)
        for n in range(1, len(second)):
            with self.subTest(prefix=n):
                self.log.write_bytes(first + second[:n])
                self.check(b"")
                self.assertEqual(self.log.read_bytes(), first + second[:n])
                self.check(SECOND, ack(2, 2))
                self.assertEqual(self.log.read_bytes(), first + second)
                damaged = first + flip(second[:n], n - 1)
                self.log.write_bytes(damaged)
                self.check(SECOND)
                self.assertEqual(self.log.read_bytes(), damaged)

    def test_corrupt_or_semantically_invalid_journal_blocks_export_and_append(self):
        first, second = record(1, FIRST), record(2, SECOND)
        bad = [flip(second, n) for n in range(len(second))]
        bad.extend((record(1, SECOND), record(3, SECOND), record(2, FIRST),
                    record(2, request(63, 1, (10, 55), (10, 0))),
                    record(2, request(63, 1, (10, 55), (1500, 0))),
                    record(2, request(64, 0, (2, 0))), b"CBJ2" + bytes(60)))
        for tail in bad:
            with self.subTest(tail=tail):
                self.log.write_bytes(first + tail)
                self.check(b"")
                self.check(SECOND)
                self.assertEqual(self.log.read_bytes(), first + tail)

    def test_writer_exclusion(self):
        self.lock.touch()
        self.check(FIRST)
        self.assertTrue(self.lock.exists())
        self.assertFalse(self.log.exists())

    def test_sync_errors_and_crashes_withhold_ack_and_retry_once(self):
        first, second = record(1, FIRST), record(2, SECOND)
        for mode, call in [(mode, call) for mode in "BEA" for call in range(1, 4)] + [("T", 1)]:
            with self.subTest(mode=mode, call=call):
                self.log.write_bytes(first)
                result = self.invoke(SECOND, fault=f"{mode}{call}")
                self.assertEqual(result.returncode, 1 if mode == "E" else -signal.SIGKILL)
                self.assertEqual(result.stdout, b"")
                self.assertEqual(result.stderr, b"WFD"[:call])
                # This private temporary store has no live writer after wait.
                self.lock.unlink(missing_ok=True)
                present = len(second) if call > 1 or mode == "A" else len(second) // 2 if mode == "T" else 0
                self.assertEqual(self.log.read_bytes(), first + second[:present])
                retry = self.invoke(SECOND, fault="")
                self.assertEqual((retry.returncode, retry.stdout), (0, ack(2, 2)))
                self.assertEqual(retry.stderr, b"FD" if present == len(second) else b"WFD")
                self.assertEqual(self.log.read_bytes(), first + second)
                self.check(b"", snapshot([(63, [(1499, 2**64 - 1)]), (63, [(2, 33), (701, 44)])]))

    def test_capacity_still_permits_exact_latest_retry(self):
        def patch(version):
            return request(0, version, (2, version))
        data = b"".join(record(i + 1, patch(i)) for i in range(65536))
        self.log.write_bytes(data)
        self.check(patch(65535), ack(65536, 65536))
        self.check(patch(65536))
        self.assertTrue(self.log.read_bytes() == data)


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trial", type=Path)
    parser.add_argument("gate", type=Path)
    args = parser.parse_args()
    trial, gate = args.trial.resolve(), args.gate.resolve()
    native_main(argv=[__file__])
