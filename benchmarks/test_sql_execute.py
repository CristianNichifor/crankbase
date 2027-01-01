# SPDX-License-Identifier: Apache-2.0
"""Compare bounded SQL execution on real indexed PAX files to a row model."""

import argparse
import operator
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import unittest

if __package__:
    from .test_selective import COLUMN_BYTES, HEADER_BYTES, expected_sidecar, sidecar_path
    from .test_store import MAX, STRIDE, segment_path, write_manifest, write_segment
else:
    from test_selective import COLUMN_BYTES, HEADER_BYTES, expected_sidecar, sidecar_path
    from test_store import MAX, STRIDE, segment_path, write_manifest, write_segment


@unittest.skipUnless(__name__ == "__main__", "needs native SQL fixture and read trace")
class Execution(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cb-sql-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def publish(self, batches):
        width = len(batches[0][0])
        entries = [write_segment(self.root, 10+i, 20+i, rows) for i, rows in enumerate(batches)]
        write_manifest(self.root, width, entries)
        for entry in entries:
            sidecar_path(self.root, entry[1]).write_bytes(expected_sidecar(self.root, entry, width))
        self.catalog = 72 + (32 + 68 + width * 4) * len(entries)
        self.headers = HEADER_BYTES * len(entries)
        self.pages = sum((len(rows) + STRIDE - 1) // STRIDE for rows in batches)

    def query(self, statement, expected=(), *, status=0, stripes=None):
        output = "".join(f"{word}\n" for word in expected).encode()
        for binary in (program, trace) if stripes is not None else (program,):
            run = subprocess.run([binary], cwd=self.root, input=statement.encode(),
                                 capture_output=True, timeout=30)
            self.assertEqual((run.returncode, run.stdout), (status, output), (statement, run.stderr))
            if binary == trace:
                reported = re.fullmatch(rb"calls=([0-9]+) bytes=([0-9]+)\n", run.stderr)
                self.assertIsNotNone(reported, run.stderr)
                # A denied request has opened only the pinned catalog. An
                # authorized COUNT(*) without a predicate also checks headers.
                count = self.catalog
                if status != 2:
                    count += self.headers + self.pages * stripes * COLUMN_BYTES
                self.assertEqual(int(reported[2]), count, statement)

    def test_row_reference_across_short_segments_and_pages(self):
        rows = [((i * 3) % 17, i * i, i + 1) for i in range(561)]
        self.publish([rows[:257], rows[257:259], rows[259:]])
        for symbol, op in (("=", operator.eq), ("<>", operator.ne), ("<", operator.lt),
                           ("<=", operator.le), (">", operator.gt), (">=", operator.ge)):
            with self.subTest(op=symbol):
                selected = [r[1] for r in rows[1:] if op(r[0], 9)]
                clause = f" from data where c0 {symbol} 9"
                self.query("select c1" + clause, selected)
                self.query("select c1" + clause + " limit 2;", selected[:2])
                self.query("select count(*)" + clause, [len(selected)])
                self.query("select sum(c1)" + clause + " limit 1", [sum(selected)])

    def test_grants_and_distinct_read_counts_at_full_width(self):
        self.publish([[(0, 7) + (9,) * 1498, (1, 21) + (3,) * 1498]])
        for statement in ("select c2 from data", "select sum(c1499) from data",
                          "select c1 from data where c1499 < 5 limit 0",
                          "select count(*) from data where c2=9"):
            self.query(statement, status=2, stripes=0)
        self.query("select count(*) from data", [1], stripes=0)
        self.query("select c1 from data", [21], stripes=1)
        self.query("select count(*) from data where c1=21", [1], stripes=1)
        self.query("select sum(c1) from data where c1=21", [21], stripes=1)
        self.query("select c1 from data where c0>0", [21], stripes=2)

    def test_global_ordinal_range_limit_and_output_capacity(self):
        rows = [(i, i) for i in range(2051)]
        self.publish([rows[:2048], rows[2048:]])
        self.query("select count(*) from data", [2048])
        self.query("select c1 from data where c0>=2048", [2048])
        self.query("select c1 from data limit 1024", range(1, 1025))
        self.query("select c1 from data limit 1025", status=4)
        self.query("select c1 from data", status=4)

    def test_empty_aggregates_and_checked_sum(self):
        self.publish([[(1, MAX), (2, MAX)], [(3, 1)]])
        self.query("select sum(c1) from data where c0<=2", [MAX])
        self.query("select sum(c1) from data", status=3)
        self.query("select sum(c1) from data where c0=1", ["NULL"])
        self.query("select count(*) from data where c0=1", [0])
        self.query("select c1 from data where c0=1")
        self.query("select count(*) from data limit 0")
        self.query("select sum(c1) from data limit 0")

    def test_crc_failure_in_later_segment_withholds_earlier_output(self):
        self.publish([[(1, 2, 3), (2, 3, 4)], [(3, 4, 5)]])
        path = segment_path(self.root, 21)
        original = path.read_bytes()
        for offset in (0, HEADER_BYTES, HEADER_BYTES + COLUMN_BYTES,
                       HEADER_BYTES + COLUMN_BYTES + 8):
            damaged = bytearray(original)
            damaged[offset] ^= 1
            path.write_bytes(damaged)
            self.query("select c1 from data where c0>0 limit 1", status=5)
        damaged = bytearray(original)
        damaged[HEADER_BYTES + 2 * COLUMN_BYTES] ^= 1
        path.write_bytes(damaged)
        self.query("select c1 from data where c0>0 limit 1", [3], stripes=2)
        sidecar_path(self.root, 21).unlink()
        self.query("select count(*) from data", status=1)

    def test_unbound_input_and_extra_statements_fail_before_output(self):
        self.publish([[(0, 3), (1, 4)]])
        for statement in ("select c0 from data where c1=$1", "select c0 from data; select c1 from data",
                          "select c1 from data" + " " * 4096):
            self.query(statement, status=1)


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("program", type=Path)
    parser.add_argument("trace", type=Path)
    args = parser.parse_args()
    program, trace = args.program.resolve(), args.trace.resolve()
    native_main(argv=[__file__])
