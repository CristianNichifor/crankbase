# SPDX-License-Identifier: Apache-2.0
"""Check durable Row inserts, peer isolation and retries over loopback."""

import argparse
from pathlib import Path
import select
import socket
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest

if __package__:
    from .test_row import MASK64, checksum, expected_output, frame, make_batches, word
else:
    from test_row import MASK64, checksum, expected_output, frame, make_batches, word

MAGIC = 0x31524243
REPLY = struct.Struct("<QQ")


def insert(key, value):
    return struct.pack("<QQQ", MAGIC, key, value)


def receive(peer):
    reply = bytearray()
    while len(reply) < REPLY.size:
        part = peer.recv(REPLY.size - len(reply))
        if not part:
            raise EOFError(f"incomplete acknowledgement after {len(reply)} bytes")
        reply.extend(part)
    return REPLY.unpack(reply)


def connect(peer):
    return socket.create_connection(peer.getpeername(), timeout=10)


def manifest(wal, count):
    body = struct.pack("<5Q", 0x314D4252, 1, len(wal), count, checksum(wal))
    return body + word(checksum(body))


@unittest.skipUnless(__name__ == "__main__", "needs compiler, native Row server and reader")
class RowServer(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cb-row-server-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = self.root / "store"
        self.store.mkdir()
        self.wal = self.store / "ROW.WAL"
        self.head = self.store / "ROW.MANIFEST"

    def verify(self, rows):
        batches = [[(key, value, False)] for key, value in rows]
        wal = b"".join(make_batches(batches))
        self.assertEqual(self.wal.read_bytes(), wal)
        self.assertEqual(self.head.read_bytes(), manifest(wal, len(rows)))
        # A separate reader must already see the published generation.
        key = rows[-1][0]
        for snapshot in (len(rows) - 1, len(rows)):
            result = subprocess.run([reader], input=word(key) + word(snapshot), cwd=self.store,
                                    capture_output=True, timeout=10, check=True)
            self.assertEqual(result.stdout, expected_output(batches, key, snapshot))

    def test_fragment_pipeline_and_invalid_peers(self):
        rows = [(0, MASK64), (MASK64, 0), (9, 17)]
        with serve(compiler, server, self.root) as (fast, _), connect(fast) as slow:
            partial = insert(*rows[-1])
            slow.sendall(partial[:-1])
            fast.sendall(insert(*rows[0]) + insert(*rows[1]) + insert(*rows[0]))
            self.assertEqual(receive(fast), (1, 1))
            self.assertEqual(receive(fast), (2, 2))
            self.assertEqual(receive(fast), (1, 2))
            self.assertFalse(select.select([slow], [], [], 0)[0])
            self.verify(rows[:2])
            for bad in (insert(0, 0), word(MAGIC + 1) + word(2) + word(3)):
                with connect(fast) as other:
                    other.sendall(bad)
                    self.assertEqual(other.recv(1), b"")
            slow.sendall(partial[-1:])
            self.assertEqual(receive(slow), (3, 3))
            self.verify(rows)

    def test_competing_peers_and_duplicate_insert(self):
        rows = [(5, 6), (7, 8)]
        with serve(compiler, server, self.root) as (a, _), connect(a) as b:
            for peer, row in zip((a, b), rows):
                peer.sendall(insert(*row))
            # The two peers can be processed in either order and may share a sync.
            results = sorted((receive(peer), row) for peer, row in zip((a, b), rows))
            self.assertIn([r for r, _ in results], [[(1, 1), (2, 2)], [(1, 2), (2, 2)]])
            for peer in (a, b):
                peer.sendall(insert(10, 11))
            for peer in (a, b):
                self.assertEqual(receive(peer), (3, 3))
            self.verify([row for _, row in results] + [(10, 11)])

    def test_acknowledged_prefix_survives_kill_and_restart(self):
        children = []
        rows = [(12, 33), (4, 7)]
        with self.assertRaisesRegex(RuntimeError, "server exited with -9$"):
            with serve(compiler, server, self.root, on_start=children.append) as (peer, _):
                peer.sendall(insert(*rows[0]))
                self.assertEqual(receive(peer), (1, 1))
                children[0].kill()
                self.assertEqual(children[0].wait(timeout=10), -9)
        self.verify(rows[:1])
        # The writer marker survives SIGKILL. Only this test owns the
        # directory, and wait() established that its writer has exited.
        marker = self.store / "ROW.WRITER"
        self.assertTrue(marker.exists())
        with self.assertRaisesRegex(RuntimeError, "server exited with [1-9]"):
            with serve(compiler, server, self.root) as (peer, _):
                peer.sendall(insert(*rows[1]))
                self.assertEqual(peer.recv(1), b"")
        self.verify(rows[:1])
        marker.unlink()
        # A torn, unpublished suffix cannot make the next insert a retry.
        with self.wal.open("ab") as log:
            log.write(frame(2, 2, [(4, 99, False)])[:-1])
        with serve(compiler, server, self.root) as (peer, _):
            peer.sendall(insert(*rows[0]) + insert(*rows[1]))
            self.assertEqual(receive(peer), (1, 1))
            self.assertEqual(receive(peer), (2, 2))
            self.verify(rows)
        with serve(compiler, server, self.root) as (peer, _):
            peer.sendall(insert(*rows[0]))
            self.assertEqual(receive(peer), (1, 2))
            self.verify(rows)

    def test_full_store_still_accepts_exact_retries(self):
        rows = [(i, 2 * i) for i in range(128)]
        with serve(compiler, server, self.root) as (peer, _):
            peer.sendall(b"".join(insert(*row) for row in rows))
            for seq in range(1, 129):
                self.assertEqual(receive(peer), (seq, seq))
            with connect(peer) as overflow:
                overflow.sendall(insert(128, 256))
                self.assertEqual(overflow.recv(1), b"")
            peer.sendall(insert(*rows[0]))
            self.assertEqual(receive(peer), (1, 128))
            self.verify(rows)

    def test_reject_incompatible_row_histories_before_serving(self):
        first = frame(1, 1, [(3, 4, False)])
        for records in ([frame(7, 1, [(3, 4, False)])],
                        [frame(1, 1, [(3, 0, True)])],
                        [frame(1, 1, [(3, 4, False), (5, 6, False)])],
                        [first, frame(2, 2, [(3, 4, False)])]):
            wal = b"".join(records)
            head = manifest(wal, len(records))
            self.wal.write_bytes(wal)
            self.head.write_bytes(head)
            with self.subTest(wal=wal), self.assertRaisesRegex(RuntimeError, "server exited with [1-9]"):
                with serve(compiler, server, self.root) as (peer, _):
                    peer.sendall(insert(1, 2))
                    self.assertEqual(peer.recv(1), b"")
            self.assertEqual(self.wal.read_bytes(), wal)
            self.assertEqual(self.head.read_bytes(), head)


if __name__ == "__main__":
    from resident import serve
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("compiler", "server", "reader"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    compiler, server, reader = (p.resolve() for p in (args.compiler, args.server, args.reader))
    native_main(argv=[__file__])
