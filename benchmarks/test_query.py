# SPDX-License-Identifier: Apache-2.0
"""Exercise the hosted CBQ1 runner with caller-built little-endian pages."""

import argparse
from itertools import islice
from pathlib import Path
import struct
import subprocess
from tempfile import TemporaryFile
import unittest

HEADER = struct.Struct("<4sIHH")
FULL = 0xFFFF
MAX = (1 << 64) - 1
STRIDE = 256


def write_pages(stream, records):
    """Transpose one batch at a time. Even a single live row has full strides."""
    source = iter(records)
    while batch := list(islice(source, STRIDE)):
        padding = b"\xff" * (8 * (STRIDE - len(batch)))
        live = struct.Struct(f"<{len(batch)}Q")
        for column in zip(*batch, strict=True):
            stream.write(live.pack(*column))
            stream.write(padding)


def answer(records, projection):
    """Reduce original logical rows without inspecting the encoded stream."""
    rows = width = selected = total = weighted = 0
    for record in records:
        rows += 1
        width = len(record)
        keep = record[0] < 256
        selected += keep
        if projection == FULL:
            total += sum(record)
            if keep:
                weighted += sum(i * value for i, value in enumerate(record, 1))
        elif keep:
            total += record[projection]
    if total > MAX or weighted > MAX:
        return None
    if projection == FULL:
        fields = rows, width, (rows + 65535) // 65536, (rows + 255) // 256, selected, total, weighted
    else:
        # Projecting a key reuses a physical cell even though both roles count.
        distinct = rows + (selected if projection != 0 else 0)
        fields = rows, selected, total, rows, selected, rows * width - distinct
    return "".join(f"{n}\n" for n in fields).encode("ascii")


@unittest.skipUnless(__name__ == "__main__", "needs hosted query executable")
class HostedQuery(unittest.TestCase):
    def invoke(self, expected, **source):
        run = subprocess.run([program], capture_output=True, timeout=30, **source)
        self.assertEqual(run.returncode, 1 if expected is None else 0, run.stderr[:240])
        self.assertEqual(run.stdout, expected or b"")

    def check(self, rows, width, records, projections):
        with TemporaryFile() as stream:
            stream.seek(HEADER.size)
            write_pages(stream, records())
            for projection in projections:
                with self.subTest(rows=rows, width=width, projection=projection):
                    stream.seek(0)
                    stream.write(HEADER.pack(b"CBQ1", rows, width, projection))
                    stream.seek(0)
                    self.invoke(answer(records(), projection), stdin=stream)

    def check_generated(self, rows, width):
        def records():
            for r in range(rows):
                yield [(17 * r + 31 * c + 7) % 1024 for c in range(width)]

        projections = sorted({FULL, 0, min(1, width - 1), width - 1})
        self.check(rows, width, records, projections)

    def test_boundaries(self):
        for rows, width in ((1, 1), (255, 3), (256, 2), (257, 3)):
            self.check_generated(rows, width)

    def test_wide_and_chunk(self):
        self.check_generated(257, 1500)
        self.check_generated(65_537, 2)

    def test_reused_storage(self):
        # Excluded, selected, then mixed. A stale key or unmasked payload
        # can turn an otherwise valid selected-only query into overflow.
        records = [(MAX, MAX)] * 256 + [(255, 1)] * 256 + [(256, MAX), (0, 7)]
        self.check(len(records), 2, lambda: records, (0, 1))

    def test_cross_page_overflow(self):
        # Each page passes separately. Check three aggregate overflows
        # and a selected sum exactly at the u64 limit.
        for first, last, projection in (
            ((MAX, 0), (1, 0), FULL),
            ((0, 1 << 62), (0, 1 << 62), FULL),
            ((0, MAX), (0, 1), 1),
            ((0, MAX - 1), (0, 1), 1),
        ):
            records = [first] + [(0, 0)] * 255 + [last]
            self.check(257, 2, lambda: records, (projection,))

    def test_wire_errors(self):
        page = struct.pack("<256Q", *range(STRIDE))
        valid = HEADER.pack(b"CBQ1", 1, 1, FULL) + page
        self.invoke(answer([(0,)], FULL), input=valid)
        for length in (0, 3, 11, 12, 13, len(valid) - 1):
            with self.subTest(truncated_at=length):
                self.invoke(None, input=valid[:length])
        for header in (
            (b"CBQ2", 1, 1, FULL),
            (b"CBQ1", 0, 1, FULL),
            (b"CBQ1", 100_000_001, 1, FULL),
            (b"CBQ1", 1, 0, FULL),
            (b"CBQ1", 1, 1501, FULL),
            (b"CBQ1", 1, 1, 1),
            (b"CBQ1", 1, 1, FULL - 1),
        ):
            with self.subTest(header=header):
                payload = page * header[2] if header[1] else b""
                self.invoke(None, input=HEADER.pack(*header) + payload)
        for projection in (FULL, 0):
            complete = HEADER.pack(b"CBQ1", 257, 1, projection) + page * 2
            with self.subTest(projection=projection):
                records = [(key,) for key in range(STRIDE)] + [(0,)]
                self.invoke(answer(records, projection), input=complete)
                self.invoke(None, input=complete[:-1])
                self.invoke(None, input=complete + b"\x00")
                self.invoke(None, input=complete + page)


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("program", type=Path)
    args, test_args = parser.parse_known_args()
    program = args.program.resolve()
    native_main(argv=[__file__, *test_args])
