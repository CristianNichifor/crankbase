# SPDX-License-Identifier: Apache-2.0
"""Exercise the opt-in indexed Hybrid SQL server through checkpoint cutovers."""

import argparse
from pathlib import Path
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest

WIDTH = 1500
HEADER = struct.Struct("<4sHHIQ")
VALUES = struct.Struct(f"<{WIDTH}Q")
SQL_HEADER = struct.Struct("<4sHHIQ")
REPLY = struct.Struct("<QQ")
QUERY_REPLY = struct.Struct("<3Q")


def cbu(key, version, c2=0):
    values = [0] * WIDTH
    values[0:3] = key, version, c2
    return HEADER.pack(b"CBU1", WIDTH, 0, 1, 0) + VALUES.pack(*values)


def sql(magic, statement):
    encoded = statement.encode("ascii")
    return SQL_HEADER.pack(magic, WIDTH, 0, len(encoded), 0) + encoded.ljust(WIDTH * 8, b"\0")


def read_exact(peer, size):
    result = bytearray()
    while len(result) < size:
        part = peer.recv(size - len(result))
        if not part:
            raise EOFError(f"short reply: {len(result)} of {size} bytes")
        result.extend(part)
    return bytes(result)


@unittest.skipUnless(__name__ == "__main__", "needs native Hybrid indexed server and generation fixtures")
class IndexedServer(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cb-indexed-server-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "store").mkdir()

    def write_cbu(self, peer, key, version, value, sequence, high):
        peer.sendall(cbu(key, version, value))
        try:
            observed = REPLY.unpack(read_exact(peer, 16))
        except EOFError as error:
            raise EOFError(f"CBU key={key} version={version} sequence={sequence}") from error
        self.assertEqual(observed, (sequence, high), f"CBU key={key} version={version}")

    def mutate(self, peer, statement, sequence, high):
        peer.sendall(sql(b"CQM1", statement))
        self.assertEqual(REPLY.unpack(read_exact(peer, 16)), (sequence, high), statement)

    def ask(self, peer, statement, expected, high):
        peer.sendall(sql(b"CQL1", statement))
        count, actual_high, status = QUERY_REPLY.unpack(read_exact(peer, 24))
        self.assertEqual((count, actual_high, status), (len(expected), high, 0), statement)
        values = struct.unpack(f"<{count}Q", read_exact(peer, count * 8)) if count else ()
        self.assertEqual(values, tuple(expected), statement)

    def test_indexed_current_sql_mutations_reopen_export_and_corruption(self):
        # Produce the immutable checkpoint through the canonical server and
        # exporter first. The indexed bootstrap reads this committed history.
        with serve(compiler, query_server, self.root) as (peer, _):
            seed = [(0, 1, 10), (1, 1, 20), (0, 2, 11), (2, 1, 30),
                    (1, 2, 21), (2, 2, 31), (0, 3, 12), (1, 3, 22)]
            for sequence, (key, version, value) in enumerate(seed, 1):
                self.write_cbu(peer, key, version, value, sequence, sequence)
        self.assertEqual(subprocess.check_output([exporter], cwd=self.root, timeout=30), b"1\n")
        built = subprocess.run([indexed_current], cwd=self.root, input=b"B", capture_output=True, timeout=30)
        self.assertEqual(built.returncode, 0, built.stderr[:240])

        with serve(compiler, indexed_server, self.root) as (peer, _):
            self.ask(peer, "SELECT c0 FROM data", (0, 1, 2), 8)
            self.ask(peer, "SELECT c1 FROM data", (3, 3, 2), 8)
            self.ask(peer, "SELECT c2 FROM data", (12, 22, 31), 8)
            self.mutate(peer, "UPDATE data SET c2=23 WHERE c0=1 AND c1=3", 9, 9)
            self.mutate(peer, "UPDATE data SET c2=23 WHERE c0=1 AND c1=3", 9, 9)
            self.mutate(peer, "INSERT INTO data (c0,c1,c2) VALUES (3,1,50)", 10, 10)
            # CBU1 continues to use the same key/version history as CQM1.
            self.write_cbu(peer, 2, 3, 32, 11, 11)
            self.ask(peer, "SELECT c2 FROM data", (12, 23, 32, 50), 11)

            tail = [(0, 4, 13), (3, 2, 51), (2, 4, 33)]
            for sequence, (key, version, value) in enumerate(tail, 12):
                self.write_cbu(peer, key, version, value, sequence, sequence)
            self.mutate(peer, "UPDATE data SET c2=24 WHERE c0=1 AND c1=4", 15, 15)
            self.write_cbu(peer, 0, 5, 14, 16, 16)
            self.ask(peer, "SELECT c1 FROM data", (5, 5, 4, 2), 16)
            self.assertEqual(subprocess.check_output([exporter], cwd=self.root, timeout=30), b"2\n")

        # The indexed service must recover through the later generation export
        # and preserve assigned mutation retries across its own restart.
        with serve(compiler, indexed_server, self.root) as (peer, _):
            self.ask(peer, "SELECT c2 FROM data", (14, 24, 33, 51), 16)
            self.mutate(peer, "UPDATE data SET c2=24 WHERE c0=1 AND c1=4", 15, 16)
            self.mutate(peer, "UPDATE data SET c2=25 WHERE c0=1 AND c1=5", 17, 17)
        with serve(compiler, indexed_server, self.root) as (peer, _):
            self.ask(peer, "SELECT c2 FROM data", (14, 25, 33, 51), 17)
            self.mutate(peer, "UPDATE data SET c2=25 WHERE c0=1 AND c1=5", 17, 17)

        live_index = self.root / "PRIMARY.live"
        self.assertTrue(live_index.is_file(), "indexed service did not publish PRIMARY.live")
        corrupted = bytearray(live_index.read_bytes())
        self.assertGreater(len(corrupted), 0)
        corrupted[-1] ^= 0x80
        live_index.write_bytes(corrupted)
        with self.assertRaisesRegex(RuntimeError, "server exited with 3$"):
            with serve(compiler, indexed_server, self.root) as (peer, _):
                peer.sendall(sql(b"CQL1", "SELECT c0 FROM data"))
                self.assertEqual(peer.recv(1), b"")
        # A bad derived file must never impair canonical writer recovery.
        with serve(compiler, query_server, self.root) as (peer, _):
            self.ask(peer, "SELECT c2 FROM data", (14, 25, 33, 51), 17)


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
    indexed_current = out / "indexed_current/program"
    indexed_server = out / "indexed_query_server/program"
    native_main(argv=[__file__])
