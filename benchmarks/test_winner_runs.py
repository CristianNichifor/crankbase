# SPDX-License-Identifier: Apache-2.0
"""Compare bounded winner runs and reopened point reads with a full replay."""

import argparse
from pathlib import Path
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest

WORD = struct.Struct("<Q")
ROW = struct.Struct("<5Q")
RECORD = struct.Struct("<8Q")
STATUS = struct.Struct("<4Q")
LIMIT = 4096
MAX = (1 << 64) - 1
VALUE, NULL, DELETED = 1, 2, 3


class Replay:
    def __init__(self):
        self.events = bytearray()
        self.latest = {}
        self.runs = []
        self.hot = {}

    def add(self, key, value=0, state=VALUE):
        version = self.latest[key][2] + 1 if key in self.latest else 1
        row = (key, len(self.events) // ROW.size + 1, version, value, state)
        self.events.extend(ROW.pack(*row))
        self.latest[key] = row
        if key not in self.hot and len(self.hot) == LIMIT:
            self.runs.append(self.hot)
            self.hot = {}
        self.hot[key] = row

    def status(self):
        live = sum(row[4] != DELETED for row in self.latest.values())
        return STATUS.pack(len(self.events) // ROW.size, live, len(self.runs), len(self.hot))

    def reply(self, keys):
        return self.status() + b"".join(
            ROW.pack(*self.latest.get(key, (key, 0, 0, 0, 0))) for key in keys
        )

    def snapshot(self):
        data = bytearray()
        directory = bytearray()
        first = 1
        runs = self.runs + ([self.hot] if self.hot else [])
        for run in runs:
            rows = b"".join(ROW.pack(*run[key]) for key in sorted(run))
            last = max(row[1] for row in run.values())
            directory.extend(RECORD.pack(len(data), len(run), min(run), max(run),
                                         first, last, 1, fnv64(rows)))
            data.extend(rows)
            first = last + 1
        high, live, _, _ = STATUS.unpack(self.status())
        directory.extend(RECORD.pack(0x31574243, 1, LIMIT, len(runs),
                                     high, live, len(data), fnv64(self.events)))
        return data + directory + WORD.pack(fnv64(directory))


def fnv64(data):
    digest = 0xcbf29ce484222325
    for byte in data:
        digest = ((digest ^ byte) * 0x100000001b3) & MAX
    return digest


@unittest.skipUnless(__name__ == "__main__", "needs native winner index")
class WinnerRuns(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cb-winner-runs-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.file = self.root / "WINNERS"

    def invoke(self, request, expected=b"", *, code=1):
        result = subprocess.run([binary], cwd=self.root, input=request,
                                capture_output=True, timeout=90)
        self.assertEqual(result.returncode, code, result.stderr[:240])
        self.assertEqual(result.stdout, expected)

    def build(self, replay):
        self.invoke(b"B" + replay.events, replay.status(), code=0)
        expected = replay.snapshot()
        self.assertEqual(self.file.read_bytes(), expected)
        return expected

    def query(self, replay, keys):
        self.invoke(b"Q" + b"".join(map(WORD.pack, keys)), replay.reply(keys), code=0)

    def test_empty_and_full_hot_set(self):
        replay = Replay()
        self.build(replay)
        self.query(replay, [0, MAX])
        for key in reversed(range(LIMIT)):
            replay.add(key, MAX - key)
        replay.add(0, state=DELETED)
        replay.add(1, state=NULL)
        self.build(replay)
        self.query(replay, [0, 1, LIMIT - 1, LIMIT, MAX])

    def test_many_runs_and_reopened_winners(self):
        replay = Replay()
        # A permutation spreads neighboring keys across different runs.
        for i in range(65537):
            replay.add((i * 4051) % 65537, MAX - i)
        replay.add(MAX, state=DELETED)
        replay.add(1 << 63, state=NULL)
        replay.add(0, state=DELETED)
        replay.add(4051, state=NULL)
        replay.add(8102, 0)
        self.build(replay)
        probes = [0, 4051, 8102, 65537, 1 << 63, MAX, MAX - 1, 0]
        for run in replay.runs:
            probes.extend((min(run), max(run), sorted(run)[LIMIT // 2]))
        self.query(replay, probes)
        self.query(replay, sorted(replay.latest, reverse=True))

    def test_delete_and_reinsert_across_runs(self):
        replay = Replay()
        replay.add(MAX, 17)
        for key in range(LIMIT):
            replay.add(key)
        replay.add(MAX, state=DELETED)
        for key in range(LIMIT, LIMIT * 2):
            replay.add(key)
        replay.add(MAX, 42)
        self.build(replay)
        self.query(replay, [MAX, 0, LIMIT, LIMIT * 2])

    def test_resealed_version_regression_in_hot_tail(self):
        replay = Replay()
        for key in range(LIMIT):
            replay.add(key)
        replay.add(LIMIT)
        replay.add(0, 17)
        self.build(replay)
        # Keep the newer LSN, but reuse the version from the sealed run.
        # The file still has correct hashes, key order and live cardinality.
        replay.hot[0] = (0, LIMIT + 2, 1, 17, VALUE)
        self.file.write_bytes(replay.snapshot())
        self.invoke(b"Q" + WORD.pack(LIMIT))

    def test_bad_requests_preserve_last_snapshot(self):
        self.invoke(b"Q")
        replay = Replay()
        replay.add(7, 42)
        original = self.build(replay)
        self.invoke(b"")
        self.invoke(b"X")
        self.invoke(b"Q" + WORD.pack(7) + b"\x00", replay.reply([7]))
        for row in [
            (7, 3, 2, 0, VALUE), (7, 1, 2, 0, VALUE),
            (7, 2, 1, 0, VALUE), (7, 2, 3, 0, VALUE), (8, 2, 2, 0, VALUE),
            (7, 2, 2, 0, 0), (7, 2, 2, 0, 4),
            (7, 2, 2, 1, NULL), (7, 2, 2, 1, DELETED),
        ]:
            with self.subTest(row=row):
                self.invoke(b"B" + replay.events + ROW.pack(*row))
                self.assertEqual(self.file.read_bytes(), original)
        for key in range(8, LIMIT + 9):
            replay.add(key)
        self.invoke(b"B" + replay.events + b"\x00")
        self.invoke(b"B" + replay.events + ROW.pack(7, LIMIT + 3, 1, 0, VALUE))
        self.assertEqual(self.file.read_bytes(), original)

    def test_file_damage_and_resealed_semantic_errors(self):
        replay = Replay()
        for key in range(4):
            replay.add(key, 99)
        original = self.build(replay)
        directory = 4 * ROW.size
        footer = directory + RECORD.size

        def check(data):
            self.file.write_bytes(data)
            self.invoke(b"Q" + WORD.pack(3))
            self.assertEqual(self.file.read_bytes(), data)

        # Both first keys claim two updates by LSN 3. Individual versions
        # and total mutations fit, but their combined history cannot fit.
        impossible = Replay()
        for key in (0, 0, 1, 1, 2):
            impossible.add(key)
        impossible.hot[1] = (1, 3, 2, 0, VALUE)
        check(impossible.snapshot())

        for data in (b"", original[:-1], original + b"\x00"):
            check(data)
        for offset in (0, directory, footer, len(original) - 1):
            with self.subTest(flip=offset):
                data = original.copy()
                data[offset] ^= 1
                check(data)
        # Recompute both checksums to reach the structural checks.
        for offset, value in [
            (ROW.size, 0), (ROW.size + 8, 1), (ROW.size + 8, 5), (ROW.size + 16, 0),
            (ROW.size + 32, NULL), (ROW.size + 32, DELETED), (ROW.size + 32, 4),
            (directory, 1), (directory + 8, MAX), (directory + 16, 1),
            (directory + 24, 2), (directory + 32, 2), (directory + 48, 2),
            (footer, 0), (footer + 8, 2), (footer + 16, LIMIT + 1),
            (footer + 24, MAX), (footer + 32, 3), (footer + 40, 3),
            (footer + 48, MAX),
        ]:
            with self.subTest(offset=offset, value=value):
                data = original.copy()
                WORD.pack_into(data, offset, value)
                WORD.pack_into(data, footer - WORD.size, fnv64(data[:directory]))
                WORD.pack_into(data, -WORD.size, fnv64(data[directory:-WORD.size]))
                check(data)


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    binary = parser.parse_args().binary.resolve()
    native_main(argv=[__file__])
