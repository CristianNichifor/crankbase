# SPDX-License-Identifier: Apache-2.0
"""Check indexed PostgreSQL reads against an independent model of durable winners."""

import argparse
import os
import signal
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, ROUND_HALF_UP, localcontext
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest


AVG = "SELECT c2, AVG(c0) FROM data GROUP BY c2"
BIGINT = (0, 0, 20, 8, -1, 0)
NUMERIC = (0, 0, 1700, -1, -1, 0)


def insert(key, group):
    return f"INSERT INTO data (c0,c1,c2) VALUES ({key},1,{group})"


def grouped(winners, function):
    groups = {}
    for key, group in winners.items():
        groups.setdefault(group, []).append(key)
    result = []
    for group, keys in sorted(groups.items()):
        if function == "avg":
            with localcontext() as context:
                context.prec = 48
                context.rounding = ROUND_HALF_UP
                value = f"{Decimal(sum(keys)) / len(keys):.16f}"
        elif function == "count":
            value = str(len(keys))
        else:
            value = str(sum(keys))
        result.append([str(group), value])
    return result


@unittest.skipUnless(__name__ == "__main__", "needs native indexed pgwire service")
class PgIndexed(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix="cb-pg-indexed-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / "store").mkdir()

    def error(self, peer, sql, code):
        messages = query(peer, sql)
        self.assertEqual([tag for tag, _ in messages], [b"E", b"Z"], sql)
        self.assertEqual(decode_error(messages[0][1])["C"], code, sql)

    def write(self, peer, sql, command="INSERT 0 1"):
        self.assertEqual(rows(query(peer, sql)), ([], [], [command]), sql)

    def high(self, peer, expected):
        one(peer, "SELECT crank_lsn()", "crank_lsn", [str(expected)], "SELECT 1")

    def read(self, peer, floor, function="avg"):
        expression = {"avg": "AVG(c0)", "count": "COUNT(*)", "sum": "SUM(c0)"}[function]
        sql = f"SELECT c2, {expression} FROM data GROUP BY c2 AT LEAST LSN {floor}"
        descriptions, data, commands = rows(query(peer, sql))
        field = NUMERIC if function == "avg" else BIGINT
        self.assertEqual(descriptions, [[("c2", *BIGINT), (function, *field)]])
        self.assertEqual(commands, [f"SELECT {len(data)}"])
        return data

    def test_sync_failure_and_process_kill_preserve_acknowledged_prefix(self):
        with serve(compiler, server, self.root) as (writer, _):
            startup(writer)
            self.write(writer, insert(0, 7))
        for key, fault, status in [(1, "SE", 3), (2, "SB", -signal.SIGKILL)]:
            children = []
            trace = self.root / fault
            with self.assertRaisesRegex(RuntimeError, f"^server exited with {status}$"):
                with patch.dict(os.environ, CB_GENERATION_FAULT=fault, CB_SKIP_RECOVERY_SYNC="1"), trace.open("wb") as sink, serve(
                        compiler, server.with_name("gate"), self.root, on_start=children.append, stderr=sink
                ) as (peer, _):
                    startup(peer)
                    peer.sendall(packet(b"Q", insert(key, 7).encode() + b"\0"))
                    reply = peer.recv(1)
                    children[0].wait(timeout=10)
            self.assertEqual(trace.read_bytes(), fault.encode())
            self.assertEqual(reply, b"")
            # This private fixture has waited for its sole writer to exit.
            (self.root / "store/VERSIONS.WRITER").unlink(missing_ok=True)
            with serve(compiler, server, self.root) as (writer, _):
                startup(writer)
                self.write(writer, insert(key, 7))
                self.high(writer, key + 1)
                self.assertEqual(self.read(writer, key + 1, "count"), [["7", str(key + 1)]])

    def test_all_slots_recover_and_existing_updates_survive_capacity(self):
        with serve(compiler, server, self.root) as (writer, _):
            startup(writer)
            for key in range(4096):
                self.write(writer, insert(2 * key, 7))
            self.error(writer, insert(1, 7), "53300")
            self.high(writer, 4096)
            self.write(writer, "UPDATE data SET c2=8 WHERE c0=8190 AND c1=1", "UPDATE 1")
        with serve(compiler, server, self.root) as (peer, _):
            startup(peer)
            self.high(peer, 4097)
            self.assertEqual(self.read(peer, 4097, "count"), [["7", "4095"], ["8", "1"]])

    def test_concurrent_reads_observe_complete_committed_prefixes(self):
        with serve(compiler, server, self.root) as (writer, _), connect(writer) as reader:
            startup(writer)
            startup(reader)
            self.high(reader, 0)
            winners = {}
            barrier = Barrier(2, timeout=10)

            def race(operation, *args):
                barrier.wait()
                return operation(*args)

            with ThreadPoolExecutor(max_workers=2) as pool:
                for high in range(1, 49):
                    key, group = 900001 - 37 * high, high % 7
                    before = grouped(winners, "avg")
                    winners[key] = group
                    after = grouped(winners, "avg")
                    # The prior ACK is the reader's floor. Only the single
                    # racing commit may or may not be visible in this read.
                    write = pool.submit(race, self.write, writer, insert(key, group))
                    read = pool.submit(race, self.read, reader, high - 1)
                    write.result()
                    self.assertIn(read.result(), (before, after), high)
                    self.high(writer, high)
                    self.assertEqual(self.read(reader, high), after)
            self.error(reader, f"{AVG} AT LEAST LSN 49", "40001")
            self.high(reader, 48)

    def test_recovery_retry_conflict_and_group_move(self):
        winners = {999999: 2, 0: 1, 5: 1, 3: 1, 11: 2, 7: 2}
        move = "UPDATE data SET c2=1 WHERE c0=999999 AND c1=1"
        with serve(compiler, server, self.root) as (peer, _):
            startup(peer)
            for key, group in winners.items():
                self.write(peer, insert(key, group))
            self.assertEqual(self.read(peer, 6), grouped(winners, "avg"))
            self.write(peer, move, "UPDATE 1")
            winners[999999] = 1
            self.write(peer, insert(12345, 2))
            winners[12345] = 2
            self.high(peer, 8)
            # Inspect the canonical records at ACK time, before shutdown.
            history = (self.root / "store" / "INDEXED.WAL").read_bytes()
            self.assertEqual(len(history), 8 * 40)
            self.assertEqual(list(struct.iter_unpack("<4Q8x", history))[-2:],
                             [(7, 999999, 2, 1), (8, 12345, 1, 2)])
        with serve(compiler, server, self.root) as (peer, _):
            startup(peer)
            self.high(peer, 8)
            self.write(peer, move, "UPDATE 1")
            self.error(peer, "UPDATE data SET c2=3 WHERE c0=999999 AND c1=1", "40001")
            self.error(peer, insert(1000000, 1), "42501")
            self.high(peer, 8)
            point = "SELECT c2 FROM data WHERE c0=999999"
            self.error(peer, f"{point} AT LEAST LSN 9", "40001")
            one(peer, f"{point} AT LEAST LSN 8", "c2", ["1"], "SELECT 1")
            one(peer, "SELECT c2 FROM data WHERE c0=42", "c2", [], "SELECT 0")
            self.error(peer, "SELECT c2 FROM data WHERE c0=1000000", "42501")
            for function in ("avg", "count", "sum"):
                self.assertEqual(self.read(peer, 8, function), grouped(winners, function))
            self.write(peer, "UPDATE data SET c2=9 WHERE c0=999999 AND c1=2", "UPDATE 1")
            winners[999999] = 9
        with serve(compiler, server, self.root) as (peer, _):
            startup(peer)
            self.high(peer, 9)
            self.assertEqual(self.read(peer, 9), grouped(winners, "avg"))

    def test_numeric_average_retains_low_digits_and_sparse_zeroes(self):
        with serve(compiler, server, self.root) as (peer, _):
            startup(peer)
            # Values above 2**53 lose precision with a binary64 accumulator.
            for key, value in enumerate((9007199254740993, 9007199254740994, 9007199254740996)):
                self.write(peer, insert(key, value))
            for column, expected in ((2, "9007199254740994.3333333333333333"),
                                     (1499, "0.0000000000000000")):
                sql = f"SELECT c1, AVG(c{column}) FROM data GROUP BY c1"
                self.assertEqual(rows(query(peer, sql))[1:], ([["1", expected]], ["SELECT 1"]))
            self.error(peer, "SELECT c1, AVG(c3) FROM data GROUP BY c1", "42501")
            self.high(peer, 3)

    def test_damaged_wal_refuses_startup_without_rewriting_history(self):
        with serve(compiler, server, self.root) as (peer, _):
            startup(peer)
            self.write(peer, insert(17, 7))
            self.write(peer, insert(29, 9))
        wal = self.root / "store" / "INDEXED.WAL"
        history = wal.read_bytes()
        self.assertEqual(len(history), 80)
        for damaged in (history[:-1], history[:24] + bytes([history[24] ^ 1]) + history[25:]):
            wal.write_bytes(damaged)
            with self.assertRaisesRegex(RuntimeError, "server exited with 3$"):
                with serve(compiler, server, self.root) as (peer, _):
                    self.assertEqual(peer.recv(1), b"")
            self.assertEqual(wal.read_bytes(), damaged)

    def test_group_capacity_rejects_partial_result_and_recovers(self):
        with serve(compiler, server, self.root) as (peer, _):
            startup(peer)
            winners = {i: i for i in range(128)}
            for key, group in winners.items():
                self.write(peer, insert(key, group))
            self.assertEqual(self.read(peer, 128), grouped(winners, "avg"))
            self.write(peer, insert(128, 128))
            self.error(peer, AVG, "54000")
            self.write(peer, "UPDATE data SET c2=0 WHERE c0=128 AND c1=1", "UPDATE 1")
            winners[128] = 0
            self.assertEqual(self.read(peer, 130), grouped(winners, "avg"))
        with serve(compiler, server, self.root) as (peer, _):
            startup(peer)
            self.high(peer, 130)
            self.assertEqual(self.read(peer, 130), grouped(winners, "avg"))
            one(peer, "SELECT c1 FROM data WHERE c0=128", "c1", ["2"], "SELECT 1")


if __name__ == "__main__":
    from resident import serve
    from test_pg_current import packet, decode_error, one, query, rows, startup
    from test_updates import connect
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("generations", type=Path)
    args = parser.parse_args()
    compiler = args.compiler.resolve()
    server = args.generations.resolve() / "pg_indexed" / "program"
    native_main(argv=[__file__])
