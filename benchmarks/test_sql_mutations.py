# SPDX-License-Identifier: Apache-2.0
"""Exercise durable SQL inserts and updates through the live Hybrid peer."""

import argparse
import os
from pathlib import Path
import select
import signal
import socket
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

WIDTH = 1500
HEADER = struct.Struct("<4sHHIQ")
VALUES = struct.Struct(f"<{WIDTH}Q")
SQL_HEADER = struct.Struct("<4sHHIQ")
MUTATION_REPLY = struct.Struct("<QQ")
QUERY_REPLY = struct.Struct("<3Q")


def mutation(statement):
    encoded = statement.encode("ascii")
    return SQL_HEADER.pack(b"CQM1", WIDTH, 0, len(encoded), 0) + encoded.ljust(WIDTH * 8, b"\0")


def query(statement):
    encoded = statement.encode("ascii")
    return SQL_HEADER.pack(b"CQL1", WIDTH, 0, len(encoded), 0) + encoded.ljust(WIDTH * 8, b"\0")


def cbu(key, version, c2, last=0):
    values = [0] * WIDTH
    values[0:3] = key, version, c2
    values[1499] = last
    return HEADER.pack(b"CBU1", WIDTH, 0, 1, 0) + VALUES.pack(*values)


def read_exact(peer, size):
    result = bytearray()
    while len(result) < size:
        part = peer.recv(size - len(result))
        if not part:
            raise EOFError(f"short reply: {len(result)} of {size} bytes")
        result.extend(part)
    return bytes(result)


def connect(peer):
    return socket.create_connection(peer.getpeername(), timeout=10)


@unittest.skipUnless(__name__ == "__main__", "needs native Hybrid query server and sync gate")
class SQLMutations(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cb-sql-mutations-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "store").mkdir()

    def write(self, peer, statement, sequence, high):
        peer.sendall(mutation(statement))
        observed = MUTATION_REPLY.unpack(read_exact(peer, MUTATION_REPLY.size))
        self.assertEqual(observed, (sequence, high), statement)

    def expect_close(self, peer, statement):
        peer.sendall(mutation(statement))
        self.assertEqual(peer.recv(1), b"")

    def ask(self, peer, statement, values, high):
        peer.sendall(query(statement))
        count, actual_high, status = QUERY_REPLY.unpack(read_exact(peer, QUERY_REPLY.size))
        self.assertEqual((count, actual_high, status), (len(values), high, 0), statement)
        actual = struct.unpack(f"<{count}Q", read_exact(peer, count * 8)) if count else ()
        self.assertEqual(actual, tuple(values), statement)

    def test_insert_update_retry_conflict_and_cbu_interop(self):
        with serve(compiler, query_server, self.root) as (peer, _):
            self.write(peer, "INSERT INTO data (c0,c1,c2) VALUES (0,1,10)", 1, 1)
            self.write(peer, "insert into data (c0, c1, c2) values (0, 1, 10)", 1, 1)
            with connect(peer) as rejected:
                self.expect_close(rejected, "INSERT INTO data (c0,c1,c2) VALUES (0,1,11)")

            self.write(peer, "INSERT INTO data (c0,c1,c2) VALUES (1,1,20)", 2, 2)
            # A normal CBU1 update and a SQL update share the same current row.
            peer.sendall(cbu(1, 2, 200, 300))
            self.assertEqual(struct.unpack("<QQ", read_exact(peer, 16)), (3, 3))
            self.write(peer, "UPDATE data SET c2=222 WHERE c0=1 AND c1=2", 4, 4)
            self.write(peer, "UPDATE data SET c2=222 WHERE c0=1 AND c1=2", 4, 4)
            with connect(peer) as rejected:
                self.expect_close(rejected, "UPDATE data SET c2=223 WHERE c0=1 AND c1=2")
            with connect(peer) as stale:
                self.expect_close(stale, "UPDATE data SET c2=222 WHERE c0=1 AND c1=1")

            self.ask(peer, "SELECT c0 FROM data", (0, 1), 4)
            self.ask(peer, "SELECT c1 FROM data", (1, 3), 4)
            self.ask(peer, "SELECT c2 FROM data", (10, 222), 4)
            self.ask(peer, "SELECT c1499 FROM data", (0, 300), 4)

            with connect(peer) as missing:
                self.expect_close(missing, "UPDATE data SET c2=5 WHERE c0=2 AND c1=1")
            with connect(peer) as invalid_padding:
                bad = mutation("INSERT INTO data (c0,c1,c2) VALUES (2,1,7)")
                invalid_padding.sendall(bad[:-1] + b"x")
                self.assertEqual(invalid_padding.recv(1), b"")
            with connect(peer) as denied:
                self.expect_close(denied, "INSERT INTO data (c0,c1,c2) VALUES (4,1,7)")
            with connect(peer) as malformed:
                bad = bytearray(mutation("INSERT INTO data (c0,c1,c2) VALUES (2,1,7)"))
                bad[6] = 1
                malformed.sendall(bad)
                self.assertEqual(malformed.recv(1), b"")
            with connect(peer) as invalid_sql:
                self.expect_close(invalid_sql, "DELETE FROM data WHERE c0=0")

        with serve(compiler, query_server, self.root) as (peer, _):
            self.ask(peer, "SELECT c2 FROM data", (10, 222), 4)
            self.ask(peer, "SELECT c1499 FROM data", (0, 300), 4)

    def test_mutations_cross_eight_row_cutover_and_restart(self):
        with serve(compiler, query_server, self.root) as (peer, _):
            self.write(peer, "INSERT INTO data (c0,c1,c2) VALUES (0,1,100)", 1, 1)
            self.write(peer, "INSERT INTO data (c0,c1,c2) VALUES (1,1,101)", 2, 2)
            self.write(peer, "UPDATE data SET c2=102 WHERE c0=0 AND c1=1", 3, 3)
            peer.sendall(cbu(1, 2, 103, 203))
            self.assertEqual(struct.unpack("<QQ", read_exact(peer, 16)), (4, 4))
            self.write(peer, "UPDATE data SET c2=104 WHERE c0=1 AND c1=2", 5, 5)
            self.write(peer, "INSERT INTO data (c0,c1,c2) VALUES (2,1,105)", 6, 6)
            self.write(peer, "INSERT INTO data (c0,c1,c2) VALUES (3,1,106)", 7, 7)
            self.write(peer, "UPDATE data SET c2=107 WHERE c0=3 AND c1=1", 8, 8)
            self.ask(peer, "SELECT c0 FROM data", (0, 1, 2, 3), 8)
        published = subprocess.check_output([exporter], cwd=self.root, timeout=30)
        self.assertEqual(published, b"1\n")

        with serve(compiler, query_server, self.root) as (peer, _):
            self.ask(peer, "SELECT c1 FROM data", (2, 3, 1, 2), 8)
            self.write(peer, "UPDATE data SET c2=104 WHERE c0=1 AND c1=2", 5, 8)
            self.write(peer, "UPDATE data SET c2=108 WHERE c0=0 AND c1=2", 9, 9)
            self.ask(peer, "SELECT c2 FROM data", (108, 104, 105, 107), 9)

    def test_competing_updates_and_acknowledged_crash(self):
        children = []
        with self.assertRaisesRegex(RuntimeError, "server exited with -9$"):
            with serve(compiler, query_server, self.root, on_start=children.append) as (peer, _):
                self.write(peer, "INSERT INTO data (c0,c1,c2) VALUES (0,1,1)", 1, 1)
                with connect(peer) as left, connect(peer) as right:
                    for contender, value in ((left, 22), (right, 33)):
                        contender.sendall(mutation(f"UPDATE data SET c2={value} WHERE c0=0 AND c1=1"))
                    replies = []
                    for conn in (left, right):
                        first = conn.recv(1)
                        replies.append(first + read_exact(conn, 15) if first else b"")
                    self.assertCountEqual(replies, [b"", MUTATION_REPLY.pack(2, 2)])
                    winner = 22 if replies[0] else 33
                children[0].kill()
                self.assertEqual(children[0].wait(timeout=10), -signal.SIGKILL)
        # Offline fixture cleanup only after confirming the prior writer is dead.
        (self.root / "store" / "VERSIONS.WRITER").unlink()
        with serve(compiler, query_server, self.root) as (peer, _):
            self.ask(peer, "SELECT c2 FROM data", (winner,), 2)
            self.write(peer, f"UPDATE data SET c2={winner} WHERE c0=0 AND c1=1", 2, 2)

    def test_capacity_reply_is_zero_sequence(self):
        limit = SLOTS * SPAN
        with serve(compiler, query_server, self.root) as (peer, _):
            self.write(peer, "INSERT INTO data (c0,c1,c2) VALUES (0,1,1)", 1, 1)
            for i in range(2, limit + 1):
                statement = f"UPDATE data SET c2={i} WHERE c0=0 AND c1={i-1}"
                self.write(peer, statement, i, i)
            next_write = f"UPDATE data SET c2=999 WHERE c0=0 AND c1={limit}"
            self.write(peer, next_write, 0, limit)
            self.write(peer, statement, limit, limit)
            self.ask(peer, "SELECT c2 FROM data", (limit,), limit)
            self.assertEqual(subprocess.check_output([exporter], cwd=self.root, timeout=30), b"1\n")
            self.write(peer, next_write, limit + 1, limit + 1)

    def test_mutation_ack_waits_for_durable_publication(self):
        children = []
        with patch.dict(os.environ, CB_GENERATION_FAULT="SP"):
            with serve(compiler, query_gate, self.root, on_start=children.append) as (writer, _):
                writer.sendall(mutation("INSERT INTO data (c0,c1,c2) VALUES (0,1,55)"))
                try:
                    wait_stopped(children[0])
                    with connect(writer) as reader:
                        reader.sendall(query("SELECT COUNT(*) FROM data"))
                        self.assertFalse(select.select([writer, reader], [], [], 0.1)[0])
                        children[0].send_signal(signal.SIGCONT)
                        self.assertEqual(MUTATION_REPLY.unpack(read_exact(writer, 16)), (1, 1))
                        self.assertEqual(QUERY_REPLY.unpack(read_exact(reader, 24)), (1, 1, 0))
                        self.assertEqual(read_exact(reader, 8), struct.pack("<Q", 1))
                finally:
                    if children[0].poll() is None:
                        children[0].send_signal(signal.SIGCONT)


if __name__ == "__main__":
    from resident import serve
    from test_generations import wait_stopped, SLOTS, SPAN
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("generations", type=Path)
    args = parser.parse_args()
    compiler, out = (path.resolve() for path in (args.compiler, args.generations))
    query_server = out / "query_server/program"
    query_gate = out / "query_server/gate"
    exporter = out / "export_generation/program"
    native_main(argv=[__file__])
