# SPDX-License-Identifier: Apache-2.0
"""Check CQL1 policy and publication through real loopback Hybrid peers."""

import argparse
from pathlib import Path
import os
import select
import signal
import json
import socket
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

WIDTH = 1500
HEADER = struct.Struct("<4sHHIQ")
VALUES = struct.Struct(f"<{WIDTH}Q")
SQL_HEADER = struct.Struct("<4sHHIQ")
REPLY = struct.Struct("<3Q")


def update(key, version):
    values = [key, version] + [(key << 48) + (version << 16) + c for c in range(2, WIDTH)]
    return HEADER.pack(b"CBU1", WIDTH, 0, 1, 0) + VALUES.pack(*values)


def query(statement):
    encoded = statement.encode("ascii")
    return SQL_HEADER.pack(b"CQL1", WIDTH, 0, len(encoded), 0) + encoded + bytes(WIDTH * 8 - len(encoded))


def read_exact(peer, size):
    data = bytearray()
    while len(data) < size:
        part = peer.recv(size - len(data))
        if not part:
            raise EOFError(f"short response: {len(data)} of {size} bytes")
        data.extend(part)
    return bytes(data)


@unittest.skipUnless(__name__ == "__main__", "needs native Hybrid query server and sync gate")
class CurrentSQL(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory(prefix="cb-current-sql-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        (self.root / "store").mkdir()

    def write(self, peer, key, version, sequence, high):
        peer.sendall(update(key, version))
        self.assertEqual(struct.unpack("<2Q", read_exact(peer, 16)), (sequence, high))

    def ask(self, peer, statement, rows=0, high=0, status=0, values=()):
        peer.sendall(query(statement))
        header = REPLY.unpack(read_exact(peer, REPLY.size))
        self.assertEqual(header, (rows, high, status), statement)
        actual = struct.unpack(f"<{rows}Q", read_exact(peer, 8 * rows)) if rows else ()
        self.assertEqual(actual, tuple(values), statement)
        return header, actual

    def test_latest_values_policy_errors_and_restart(self):
        with serve(compiler, query_server, self.root) as (peer, _):
            self.write(peer, 0, 1, 1, 1)
            self.write(peer, 1, 1, 2, 2)
            self.write(peer, 2, 1, 3, 3)
            self.write(peer, 3, 1, 4, 4)
            # A committed overwrite changes the current winner used by both
            # the user predicate and projection.
            self.write(peer, 1, 2, 5, 5)
            self.write(peer, 0, 2, 6, 6)
            self.write(peer, 2, 2, 7, 7)
            self.write(peer, 3, 2, 8, 8)
            self.ask(peer, "SELECT c0 FROM data", 4, 8, values=(0, 1, 2, 3))
            changed = (1 << 48) + (2 << 16) + 2
            self.ask(peer, "SELECT c2 FROM data WHERE c0=1", 1, 8, values=(changed,))
            self.ask(peer, "SELECT COUNT(*) FROM data WHERE c1>0", 1, 8, values=(4,))
            self.ask(peer, "SELECT SUM(c0) FROM data WHERE c1=9", 0, 8, status=1)
            self.ask(peer, "SELECT c3 FROM data", 0, 8, status=3)
            self.ask(peer, "SELECT nonsense FROM data", 0, 8, status=2)

            # A retry returns the assigned sequence without advancing high.
            peer.sendall(update(1, 2))
            self.assertEqual(struct.unpack("<2Q", read_exact(peer, 16)), (5, 8))
            self.ask(peer, "SELECT c1 FROM data WHERE c0=1", 1, 8, values=(2,))

            # The command line client uses the same real server endpoint and
            # provides an independent external framing check.
            report = subprocess.check_output(
                [sys.executable, Path(__file__).resolve().parents[1] / "clients/current_sql.py",
                 str(peer.getpeername()[1]), "SELECT COUNT(*) FROM data"], timeout=10)
            self.assertEqual(json.loads(report), {"high": 8, "values": [4]})

            with connect(peer) as denied:
                denied.sendall(update(4, 1))
                self.assertEqual(denied.recv(1), b"")
            with connect(peer) as bypass:
                bypass.sendall(HEADER.pack(b"CBL1", WIDTH, 0, 0, 0) + bytes(WIDTH * 8))
                self.assertEqual(bypass.recv(1), b"")
            with connect(peer) as malformed:
                frame = bytearray(query("SELECT COUNT(*) FROM data"))
                frame[6] = 1
                malformed.sendall(frame)
                self.assertEqual(malformed.recv(1), b"")

        with serve(compiler, query_server, self.root) as (peer, _):
            self.ask(peer, "SELECT c1 FROM data WHERE c0=1", 1, 8, values=(2,))

    def test_query_waits_for_durable_publication(self):
        children = []
        with patch.dict(os.environ, CB_GENERATION_FAULT="SP"):
            with serve(compiler, query_gate, self.root, on_start=children.append) as (writer, _):
                writer.sendall(update(0, 1))
                try:
                    wait_stopped(children[0])
                    with connect(writer) as reader:
                        reader.sendall(query("SELECT COUNT(*) FROM data"))
                        self.assertFalse(select.select([reader], [], [], 0.1)[0])
                        children[0].send_signal(signal.SIGCONT)
                        self.assertEqual(struct.unpack("<2Q", read_exact(writer, 16)), (1, 1))
                        self.ask(reader, "SELECT COUNT(*) FROM data", 1, 1, values=(1,))
                finally:
                    if children[0].poll() is None:
                        children[0].send_signal(signal.SIGCONT)


if __name__ == "__main__":
    from resident import serve
    from test_generations import wait_stopped
    from test_updates import connect
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("query_server", type=Path)
    parser.add_argument("query_gate", type=Path)
    args = parser.parse_args()
    compiler, query_server, query_gate = (path.resolve() for path in
                                          (args.compiler, args.query_server, args.query_gate))
    native_main(argv=[__file__])
