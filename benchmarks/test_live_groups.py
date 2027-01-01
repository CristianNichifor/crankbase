# SPDX-License-Identifier: Apache-2.0
"""Verify grouped SQL against the live Hybrid writer over the query wire."""

import argparse
from pathlib import Path
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest

WIDTH = 1500
CBU_HEADER = struct.Struct("<4sHHIQ")
VALUES = struct.Struct(f"<{WIDTH}Q")
SQL_HEADER = struct.Struct("<4sHHIQ")
ACK = struct.Struct("<QQ")
QUERY_HEADER = struct.Struct("<3Q")


def cbu(key, version, group, value):
    row = [0] * WIDTH
    row[0], row[1], row[2], row[1499] = key, version, group, value
    return CBU_HEADER.pack(b"CBU1", WIDTH, 0, 1, 0) + VALUES.pack(*row)


def sql(magic, statement):
    encoded = statement.encode("ascii")
    if len(encoded) > WIDTH * 8:
        raise ValueError("SQL text too long")
    return SQL_HEADER.pack(magic, WIDTH, 0, len(encoded), 0) + encoded.ljust(WIDTH * 8, b"\0")


def read_exact(peer, size):
    result = bytearray()
    while len(result) < size:
        part = peer.recv(size - len(result))
        if not part:
            raise EOFError(f"short reply: {len(result)} of {size} bytes")
        result.extend(part)
    return bytes(result)


@unittest.skipUnless(__name__ == "__main__", "needs native Hybrid grouped query server")
class LiveGroups(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cb-live-groups-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "store").mkdir()

    def write(self, peer, frame, sequence, high):
        peer.sendall(frame)
        self.assertEqual(ACK.unpack(read_exact(peer, ACK.size)), (sequence, high))

    def ask(self, peer, statement, expected, high, status=0):
        peer.sendall(sql(b"CGQ1", statement))
        count, actual_high, actual_status = QUERY_HEADER.unpack(read_exact(peer, QUERY_HEADER.size))
        self.assertEqual((count, actual_high, actual_status), (len(expected), high, status), statement)
        pairs = struct.unpack(f"<{count * 2}Q", read_exact(peer, count * 16)) if count else ()
        self.assertEqual(pairs, tuple(value for pair in expected for value in pair), statement)
        return pairs

    def test_group_sum_count_live_updates_overflow_export_and_restart(self):
        with serve(compiler, query_server, self.root) as (peer, _):
            seed = [(10, 5), (10, 7), (20, 11), (20, 13)]
            for sequence, (group, value) in enumerate(seed, 1):
                self.write(peer, cbu(sequence - 1, 1, group, value), sequence, sequence)

            sum_sql = "SELECT c2, SUM(c1499) FROM data GROUP BY c2"
            count_sql = "SELECT c2, COUNT(*) FROM data GROUP BY c2"
            self.ask(peer, sum_sql, ((10, 12), (20, 24)), 4)
            self.ask(peer, count_sql, ((10, 2), (20, 2)), 4)
            self.ask(peer, "SELECT c3, SUM(c1499) FROM data GROUP BY c3", (), 4, status=3)
            self.ask(peer, "SELECT c2, AVG(c1499) FROM data GROUP BY c2", (), 4, status=2)

            # CQM1 changes the current winner's grouping key. Its retry is
            # idempotent and reports the original LSN after further writes.
            move = "UPDATE data SET c2=20 WHERE c0=0 AND c1=1"
            peer.sendall(sql(b"CQM1", move))
            self.assertEqual(ACK.unpack(read_exact(peer, ACK.size)), (5, 5))
            peer.sendall(sql(b"CQM1", move))
            self.assertEqual(ACK.unpack(read_exact(peer, ACK.size)), (5, 5))
            self.ask(peer, sum_sql, ((10, 7), (20, 29)), 5)
            self.ask(peer, count_sql, ((10, 1), (20, 3)), 5)

            # A full CBU1 winner interoperates with CQM1 and moves key 1 to 40.
            self.write(peer, cbu(1, 2, 40, 7), 6, 6)
            self.ask(peer, sum_sql, ((20, 29), (40, 7)), 6)
            self.ask(peer, count_sql, ((20, 3), (40, 1)), 6)

            # Two live winners join at 50; the sum overflows u64 but COUNT
            # remains valid. Each write is acknowledged at its exact LSN.
            self.write(peer, cbu(2, 2, 50, (1 << 64) - 1), 7, 7)
            self.write(peer, cbu(3, 2, 50, 1), 8, 8)
            self.ask(peer, sum_sql, (), 8, status=4)
            self.ask(peer, count_sql, ((20, 1), (40, 1), (50, 2)), 8)

        self.assertEqual(subprocess.check_output([exporter], cwd=self.root, timeout=30), b"1\n")
        with serve(compiler, query_server, self.root) as (peer, _):
            self.ask(peer, count_sql, ((20, 1), (40, 1), (50, 2)), 8)
            self.ask(peer, sum_sql, (), 8, status=4)
            # Exact CBU1 retry after restart keeps the committed high LSN.
            self.write(peer, cbu(3, 2, 50, 1), 8, 8)


if __name__ == "__main__":
    from resident import serve
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("generations", type=Path)
    args = parser.parse_args()
    compiler, out = (path.resolve() for path in (args.compiler, args.generations))
    query_server = out / "query_server/program"
    exporter = out / "export_generation/program"
    native_main(argv=[__file__])
