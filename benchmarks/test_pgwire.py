# SPDX-License-Identifier: Apache-2.0
"""Check the read-only pgwire fixture with psql and independent v3 frames."""

import argparse
from pathlib import Path
import socket
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest

if __package__:
    from .test_indexed_loader import indexed
    from .test_store import segment_path
else:
    from test_indexed_loader import indexed
    from test_store import segment_path

U32 = struct.Struct("!I")


def frame(tag, body=b""):
    return tag + U32.pack(len(body) + 4) + body


def query(text):
    return frame(b"Q", text + b"\x00")


def exact(peer, size):
    result = bytearray()
    while len(result) < size:
        data = peer.recv(size - len(result))
        if not data:
            raise EOFError(f"received {len(result)} of {size} bytes")
        result.extend(data)
    return bytes(result)


def cycle(peer):
    result = []
    while True:
        tag = exact(peer, 1)
        size, = U32.unpack(exact(peer, 4))
        if not 4 <= size <= 8192:
            raise ValueError(f"invalid backend message size {size}")
        body = exact(peer, size - 4)
        if tag == b"Z":
            if body != b"I":
                raise ValueError("unexpected transaction state")
            return result
        result.append((tag, body))


def expected(name, values):
    description = b"\x00\x01" + name + b"\x00" + struct.pack("!IhIhih", 0, 0, 20, 8, -1, 0)
    messages = [(b"T", description)]
    for value in values:
        data = str(value).encode("ascii")
        field = b"\xff" * 4 if value is None else U32.pack(len(data)) + data
        messages.append((b"D", b"\x00\x01" + field))
    return messages + [(b"C", f"SELECT {len(values)}\x00".encode("ascii"))]


START = frame(b"", U32.pack(196608) + b"user\x00crankbase\x00database\x00crankbase\x00\x00")


@unittest.skipUnless(__name__ == "__main__", "needs native pg_server, loader, psql and Linux loopback grant")
class Pgwire(unittest.TestCase):
    def setUp(self):
        from resident import serve
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = self.root / "store"
        self.store.mkdir()
        self.append(1, [(i, i * 7, 8192 - i, 42) for i in range(257)])
        self.peer, _ = self.enterContext(serve(compiler, server, self.root, places=4))

    def append(self, generation, rows):
        output = subprocess.check_output([loader], cwd=self.store, input=indexed(generation, rows), timeout=10)
        self.assertEqual(output, f"{generation}\n".encode("ascii"))

    def start(self, peer):
        peer.sendall(START)
        self.check_start(peer)

    def check_start(self, peer):
        response = cycle(peer)
        self.assertEqual(response[0], (b"R", U32.pack(0)))
        self.assertTrue(all(tag == b"S" for tag, _ in response[1:]))
        self.assertIn((b"S", b"client_encoding\x00UTF8\x00"), response)

    def error(self, code):
        response = cycle(self.peer)
        self.assertEqual([tag for tag, _ in response], [b"E"])
        self.assertIn(b"C" + code, response[0][1].split(b"\x00"))
        self.assertTrue(response[0][1].endswith(b"\x00\x00"))

    def test_psql_client(self):
        port = self.peer.getpeername()[1]
        dsn = (f"host=127.0.0.1 port={port} user=crankbase dbname=crankbase "
               "sslmode=prefer gssencmode=disable connect_timeout=5")
        command = ["psql", "-X", "-w", "-qAt", "-v", "ON_ERROR_STOP=1", "-d", dsn,
                   "-c", "SELECT SUM(c1) FROM data WHERE c0 >= 255;",
                   "-c", "SELECT c2 FROM data WHERE c0 >= 255;",
                   "-c", "SELECT COUNT(*) FROM data;"]
        output = subprocess.check_output(command, timeout=15)
        self.assertEqual(output, b"3577\n7937\n7936\n257\n")

    def test_negotiation_fragment_pipeline_and_termination(self):
        peer = self.peer
        for request in (80877104, 80877103):
            peer.sendall(frame(b"", U32.pack(request)))
            self.assertEqual(exact(peer, 1), b"N")
        peer.sendall(START[:3])
        with socket.create_connection(peer.getpeername(), timeout=10) as other:
            self.start(other)
            other.sendall(query(b"SELECT c1 FROM data LIMIT 256"))
            self.assertEqual(cycle(other), expected(b"c1", [i * 7 for i in range(256)]))
        peer.sendall(START[3:] + query(b"") + query(b"SELECT SUM(c1) FROM data WHERE c0 > 256")
                     + query(b"SELECT c1 FROM data LIMIT 0") + frame(b"X"))
        self.check_start(peer)
        self.assertEqual(cycle(peer), [(b"I", b"")])
        self.assertEqual(cycle(peer), expected(b"sum", [None]))
        self.assertEqual(cycle(peer), expected(b"c1", []))
        self.assertEqual(peer.recv(1), b"")

    def test_errors_are_atomic_and_session_recovers(self):
        self.start(self.peer)
        for text, code in ((b"SELECT c3 FROM data", b"42501"),
                           (b"SELECT COUNT(*) FROM data WHERE c3 = 42", b"42501"),
                           (b"SELECT c1 FROM data", b"54000"),
                           (b"SELECT c5 FROM data", b"42703"),
                           (b"SELECT c1 FROM missing", b"42P01"),
                           (b"DELETE FROM data", b"0A000"),
                           (b"SELECT c1 FROM data LIMIT 1; SELECT c0 FROM data", b"0A000")):
            with self.subTest(sql=text):
                self.peer.sendall(query(text))
                self.error(code)
        self.append(2, [(257, 5, 6, 42)])
        self.peer.sendall(query(b"SELECT COUNT(*) FROM data"))
        self.assertEqual(cycle(self.peer), expected(b"count", [257]))

    def test_corrupt_selected_column_yields_no_rows_before_error(self):
        self.start(self.peer)
        with segment_path(self.store, 1).open("r+b") as segment:
            segment.seek(80 + 2048)
            segment.write(b"\xff")
        self.peer.sendall(query(b"SELECT c1 FROM data LIMIT 1") + query(b"SELECT c0 FROM data LIMIT 1"))
        self.error(b"58030")
        self.assertEqual(cycle(self.peer), expected(b"c0", [0]))

    def test_bigint_limits_and_atomic_overflow(self):
        from resident import serve
        self.append(2, [(257, 2**63 - 1, 0, 0), (258, 2**63, 0, 0)])
        with serve(compiler, server, self.root, places=1) as (peer, _):
            self.start(peer)
            peer.sendall(query(b"SELECT c1 FROM data WHERE c0 >= 257 LIMIT 1")
                         + query(b"SELECT c1 FROM data WHERE c0 >= 257")
                         + query(b"SELECT COUNT(*) FROM data"))
            self.assertEqual(cycle(peer), expected(b"c1", [2**63 - 1]))
            response = cycle(peer)
            self.assertEqual([tag for tag, _ in response], [b"E"])
            self.assertIn(b"C22003", response[0][1].split(b"\x00"))
            self.assertEqual(cycle(peer), expected(b"count", [259]))

    def test_unavailable_database_and_frame_boundaries(self):
        for packet in (START.replace(b"database\x00crankbase", b"database\x00elsewhere"),
                       U32.pack(4097), U32.pack(3)):
            with socket.create_connection(self.peer.getpeername(), timeout=10) as peer:
                peer.sendall(packet)
                self.assertEqual(peer.recv(1), b"")
        self.start(self.peer)
        self.peer.sendall(b"Q" + U32.pack(4096))
        self.assertEqual(self.peer.recv(1), b"")


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("compiler", "loader", "server"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    compiler, loader, server = (p.resolve() for p in (args.compiler, args.loader, args.server))
    native_main(argv=[__file__])
