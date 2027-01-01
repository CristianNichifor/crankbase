# SPDX-License-Identifier: Apache-2.0
"""Exercise the actual read-only Crank server through two PostgreSQL clients."""
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest


def message(tag, data=b""):
    return tag + struct.pack(">I", 4 + len(data)) + data


def take(peer, count):
    data = bytearray()
    while len(data) < count:
        part = peer.recv(count - len(data))
        if not part:
            raise EOFError("short pgwire frame")
        data.extend(part)
    return bytes(data)


def receive(peer):
    tag = take(peer, 1)
    size, = struct.unpack(">I", take(peer, 4))
    if not 4 <= size <= 8192:
        raise ValueError("invalid backend frame length")
    return tag, take(peer, size - 4)


def cycle(peer, packet):
    peer.sendall(packet + message(b"S"))
    replies = []
    for _ in range(300):
        tag, body = receive(peer)
        if tag == b"Z":
            if body != b"I":
                raise ValueError("connection did not return to idle")
            return replies
        replies.append((tag, body))
    raise ValueError("unbounded extended response")


@unittest.skipUnless(__name__ == "__main__", "needs native loader, pg_server, psycopg and pgx")
class Extended(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        store = root / "store"
        store.mkdir()
        rows = [(i, i * 7, 8192 - i, 42) for i in range(257)]
        self.count = len(rows)
        ack = subprocess.check_output([loader], cwd=store, input=indexed(1, rows), timeout=15)
        self.assertEqual(ack, b"1\n")
        self.peer, _ = self.enterContext(serve(compiler, server, root, places=4))
        self.peer.settimeout(4)
        self.port = self.peer.getpeername()[1]

    def startup(self):
        self.peer.sendall(message(b"", b"\0\3\0\0user\0crankbase\0\0"))
        for _ in range(16):
            if receive(self.peer) == (b"Z", b"I"):
                return
        self.fail("no ready message")

    def test_psycopg(self):
        import psycopg
        with psycopg.connect(host="127.0.0.1", port=self.port, user="crankbase", dbname="crankbase",
                             connect_timeout=5, sslmode="disable", autocommit=True, prepare_threshold=None) as conn:
            query = "SELECT c1 FROM data WHERE c0 >= %s LIMIT 3"
            for binary in (True, False):
                rows = conn.execute(query, (254,), binary=binary).fetchall()
                self.assertEqual(rows, [(1778,), (1785,), (1792,)])
                self.assertEqual(conn.execute("SELECT SUM(c1) FROM data WHERE c0 != %s", (None,),
                                              binary=binary).fetchone(), (None,))
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                conn.execute("SELECT c3 FROM data WHERE c0 = %s", (0,))
            with self.assertRaises(psycopg.errors.NumericValueOutOfRange):
                conn.execute(query, (-1,))
            self.assertEqual(conn.execute(query, (256,)).fetchall(), [(1792,)])

    def test_pgx(self):
        subprocess.run([pgx, str(self.port), str(self.count)], check=True, timeout=30)

    def test_pipeline_discards_frames_until_sync(self):
        self.startup()
        query = b"SELECT COUNT(*) FROM data WHERE c0 = $1"
        parse = message(b"P", b"\0" + query + b"\0\0\0")
        execute = message(b"E", bytes(5))
        bind = message(b"B", bytes(4) + struct.pack(">HI", 1, 1) + b"0\0\0")
        reply = cycle(self.peer, parse + message(b"B", bytes(8)) + bind + execute)
        self.assertEqual([tag for tag, _ in reply], [b"1", b"E"])
        self.assertIn(b"C08P01\0", reply[1][1])
        self.assertEqual(cycle(self.peer, bind + execute),
                         [(b"2", b""), (b"D", b"\0\1\0\0\0\1" + b"1"), (b"C", b"SELECT 1\0")])
        self.assertEqual(cycle(self.peer, execute)[0][0], b"E")

    def test_signed_limits_and_typed_formats(self):
        self.startup()
        query = b"SELECT COUNT(*) FROM data WHERE c0 <= $1"
        for oid, width in ((21, 2), (23, 4), (20, 8)):
            parse = message(b"P", b"\0" + query + b"\0" + struct.pack(">HI", 1, oid))
            desc = message(b"D", b"S\0")
            reply = cycle(self.peer, parse + desc)
            self.assertEqual(reply[1], (b"t", struct.pack(">HI", 1, oid)))
            bound = 1 << (width * 8 - 1)
            for fmt, good, bad in [(0, str(bound-1).encode(), str(bound).encode()),
                                   (1, (bound-1).to_bytes(width), bound.to_bytes(width))]:
                for value in (bad, good):
                    payload = bytes(2) + struct.pack(">HHHI", 1, fmt, 1, len(value)) + value + struct.pack(">HH", 1, 1)
                    reply = cycle(self.peer, message(b"B", payload) + message(b"E", bytes(5)))
                    if value == bad:
                        self.assertEqual(len(reply), 1)
                        self.assertIn(b"C22003\0", reply[0][1])
                    else:
                        self.assertEqual(reply[1], (b"D", struct.pack(">HIq", 1, 8, self.count)))

    def test_malformed_bodies_fail_closed_then_resync(self):
        self.startup()
        query = b"SELECT COUNT(*) FROM data WHERE c0 = $1"
        parse = message(b"P", b"\0" + query + bytes(3))
        self.assertEqual(cycle(self.peer, parse), [(b"1", b"")])
        body = bytes(4) + struct.pack(">HI", 1, 1) + b"0\0\0"
        for truncated in range(len(body)):
            tx = message(b"B", body[:truncated]) + message(b"E", bytes(5))
            reply = cycle(self.peer, tx)
            self.assertEqual([tag for tag, _ in reply], [b"E"])
            self.assertIn(b"C08P01\0", reply[0][1])
        for payload in (body + b"x", bytes(4) + struct.pack(">HI", 1, 4294967294),
                        body[:-2] + struct.pack(">HH", 1, 2)):
            self.assertIn(b"C08P01\0", cycle(self.peer, message(b"B", payload))[0][1])
        bind = message(b"B", body)
        reply = cycle(self.peer, bind + message(b"E", b"\0" + struct.pack(">I", 1)))
        self.assertEqual([tag for tag, _ in reply], [b"2", b"E"])
        self.assertIn(b"C0A000\0", reply[1][1])
        self.assertEqual(cycle(self.peer, bind + message(b"E", bytes(5)))[1][0], b"D")

    def test_describe_close_and_session_scope(self):
        self.startup()
        parse = message(b"P", b"s\0SELECT c0 FROM data WHERE c0 = $1\0\0\0")
        describe = message(b"D", b"Ss\0")
        self.peer.sendall(parse + describe + message(b"H"))
        self.assertEqual(receive(self.peer), (b"1", b""))
        self.assertEqual(receive(self.peer), (b"t", struct.pack(">HI", 1, 20)))
        self.assertEqual(receive(self.peer)[0], b"T")
        self.assertEqual(cycle(self.peer, message(b"C", b"Ss\0")), [(b"3", b"")])
        self.assertIn(b"C26000\0", cycle(self.peer, describe)[0][1])


if __name__ == "__main__":
    from resident import serve
    from test_indexed_loader import indexed
    from unit_report import native_main

    compiler, loader, server, pgx = [Path(p).resolve() for p in sys.argv[1:]]
    native_main(argv=sys.argv[:1])
