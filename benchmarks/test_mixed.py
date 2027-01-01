# SPDX-License-Identifier: Apache-2.0
"""Check SQL visibility during Hybrid cutovers using one shared store."""

import argparse
from contextlib import contextmanager
import os
from pathlib import Path
import select
import signal
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


@unittest.skipUnless(__name__ == "__main__", "needs native scoped CBU1 and pgwire history fixtures")
class Mixed(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = self.root / "store"
        self.store.mkdir()

    def writer(self, program=None, **options):
        return serve(compiler, program or scoped, self.root, stdout=subprocess.DEVNULL, **options)

    def append(self, peer, start, end):
        for key, version, seq in list(rows(end))[start - 1:]:
            peer.sendall(packet(key, version))
            self.assertEqual(receive(peer), (seq, seq))

    def retry(self, peer, high):
        for key, version, seq in latest(high):
            peer.sendall(packet(key, version))
            self.assertEqual(receive(peer), (seq, high))

    def export(self, number):
        output = subprocess.check_output([exporter], cwd=self.root, timeout=30)
        self.assertEqual(output, f"{number}\n".encode())

    @contextmanager
    def sql(self):
        with serve(compiler, history, self.root) as (peer, _):
            peer.sendall(START)
            self.assertEqual(cycle(peer)[0], (b"R", bytes(4)))
            yield peer

    def error(self, peer, statement, code):
        peer.sendall(query(statement))
        answer = cycle(peer)
        self.assertEqual([tag for tag, _ in answer], [b"E"])
        self.assertIn(b"C" + code, answer[0][1].split(b"\x00"))

    def check_sql(self, peer, high):
        # The host allows columns 0 and 1 and clips both ends of this
        # published prefix. Each version is a separate historical row.
        visible = list(rows(high))[1:-1]
        keys = [key for key, _, _ in visible]
        versions = [version for _, version, _ in visible]
        selected = [version for key, version, _ in visible if key == 1]
        self.error(peer, b"SELECT c2 FROM data", b"42501")
        self.error(peer, b"SELECT COUNT(*) FROM data WHERE c2 = 0", b"42501")
        for text, column, values in [
            (b"SELECT c0 FROM data", b"c0", keys),
            (b"SELECT c1 FROM data", b"c1", versions),
            (b"SELECT COUNT(*) FROM data", b"count", [len(visible)]),
            (b"SELECT c1 FROM data WHERE c0 = 1", b"c1", selected),
            (b"SELECT SUM(c1) FROM data WHERE c0 = 1", b"sum", [sum(selected)]),
            (b"SELECT SUM(c1) FROM data WHERE c0 = 7", b"sum", [None]),
        ]:
            peer.sendall(query(text))
            self.assertEqual(cycle(peer), expected(column, values), text)

    def test_published_sql_prefix_during_rotation_and_retry(self):
        with self.writer() as (peer, _):
            self.append(peer, 1, SPAN)
            self.export(1)
        with self.sql() as old:
            self.check_sql(old, SPAN)
            with self.writer() as (peer, _):
                self.append(peer, SPAN + 1, 2 * SPAN)
                # Stop the second exporter before its segment header. A new
                # session must still select just the first checkpoint.
                with subprocess.Popen([export_gate], cwd=self.root, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, env=dict(os.environ, CB_GENERATION_FAULT="WP")) as bg:
                    try:
                        wait_stopped(bg)
                        with self.sql() as concurrent:
                            self.append(peer, 2 * SPAN + 1, 3 * SPAN)
                            self.check_sql(concurrent, SPAN)
                            self.retry(peer, 3 * SPAN)
                            self.assertIsNone(bg.poll())
                            bg.send_signal(signal.SIGCONT)
                            self.assertEqual(bg.communicate(timeout=30), (b"2\n", b"WP"))
                            self.assertEqual(bg.returncode, 0)
                            self.check_sql(concurrent, SPAN)
                    finally:
                        if bg.poll() is None:
                            bg.kill()
                with self.sql() as second:
                    self.check_sql(second, 2 * SPAN)
                    self.export(3)
                    self.append(peer, 3 * SPAN + 1, 3 * SPAN + 1)
                    self.check_sql(second, 2 * SPAN)
                self.check_sql(old, SPAN)
            # All three source journals were reclaimed. The active tail
            # belongs to current-value replay and stays out of SQL history.
            self.assertEqual(sorted(self.store.glob("j*")), [self.store / "j0000000000000004"])
            with self.writer() as (peer, _), self.sql() as fresh:
                self.retry(peer, 3 * SPAN + 1)
                self.check_sql(fresh, 3 * SPAN)
                self.check_sql(old, SPAN)
        with self.writer(online) as (peer, _):
            peer.sendall(LIVE)
            self.assertEqual(receive(peer), (4, 3 * SPAN + 1))
            payload = b"".join(packet(*row) for row in latest(3 * SPAN + 1))
            self.assertTrue(exact(peer, len(payload)) == payload)

    def test_read_while_wal_sync_is_stopped(self):
        with self.writer() as (peer, _):
            self.append(peer, 1, SPAN)
            self.export(1)
        children = []
        with patch.dict(os.environ, CB_GENERATION_FAULT="SP"), self.sql() as reader:
            with self.writer(writer_gate, on_start=children.append, stderr=subprocess.DEVNULL) as (peer, _):
                peer.sendall(packet(*list(rows(SPAN + 1))[-1][:2]))
                try:
                    wait_stopped(children[0])
                    self.check_sql(reader, SPAN)
                    self.assertFalse(select.select([peer], [], [], 0)[0])
                finally:
                    children[0].send_signal(signal.SIGCONT)
                self.assertEqual(receive(peer), (SPAN + 1, SPAN + 1))
        with self.writer() as (peer, _):
            self.retry(peer, SPAN + 1)

    def test_prepared_statement_keeps_original_prefix(self):
        parse = frame(b"P", b"\0SELECT c1 FROM data WHERE c0 = $1\0\0\0")
        bind = frame(b"B", bytes(4) + b"\0\1\0\0\0\1" + b"1\0\0")
        execute = frame(b"E", bytes(5)) + frame(b"S")
        denied = frame(b"P", b"\0SELECT c1 FROM data WHERE c2 = $1\0\0\0")
        with self.writer() as (peer, _):
            self.append(peer, 1, SPAN)
            self.export(1)
            with self.sql() as old:
                old.sendall(parse + frame(b"S"))
                self.assertEqual(cycle(old), [(b"1", b"")])
                self.append(peer, SPAN + 1, SPAN * 2)
                self.export(2)
                old.sendall(bind + execute)
                values = [v for k, v, _ in list(rows(SPAN))[1:-1] if k == 1]
                self.assertEqual(cycle(old), [(b"2", b"")] + expected(b"c1", values)[1:])
                old.sendall(denied + bind + execute)
                replies = cycle(old)
                self.assertEqual([tag for tag, _ in replies], [b"E"])
                self.assertIn(b"C42501", replies[0][1].split(b"\0"))
                self.check_sql(old, SPAN)

    def test_incomplete_or_corrupt_catalog_refused_at_startup(self):
        def refused():
            with self.assertRaisesRegex(RuntimeError, "server exited with 1$"):
                with serve(compiler, history, self.root, on_start=lambda child: child.wait(timeout=10)):
                    pass

        with self.writer() as (peer, _):
            self.append(peer, 1, SPAN)
            refused()
            self.export(1)
        for name in ("ACTIVE", "m0000000000000001", "c0000000000000001"):
            with self.subTest(file=name):
                path = self.store / name
                original = path.read_bytes()
                path.write_bytes(original[:-1])
                refused()
                path.write_bytes(original)
        with self.writer() as (peer, _):
            self.append(peer, SPAN + 1, SPAN * 3)
            self.export(2)
            self.export(3)
        missing = self.store / "m0000000000000002"
        saved = missing.read_bytes()
        missing.unlink()
        refused()
        missing.write_bytes(saved)
        with self.sql() as reader:
            self.check_sql(reader, SPAN * 3)

    def test_denial_precedes_retry_and_mutation(self):
        # Seed key 4 through the existing unrestricted writer. Neither a
        # cached reply nor its successor may escape the restricted endpoint.
        with self.writer(online) as (peer, _):
            peer.sendall(packet(4, 1))
            self.assertEqual(receive(peer), (1, 1))
        journal = self.store / "j0000000000000001"
        before = journal.read_bytes()
        with self.writer() as (peer, _):
            for frame in (packet(4, 1), packet(4, 2), packet(63, 1), LIVE):
                with connect(peer) as bad:
                    bad.sendall(frame)
                    self.assertEqual(drain(bad), b"")
                self.assertTrue(journal.read_bytes() == before)
            peer.sendall(packet(3, 1))
            self.assertEqual(receive(peer), (2, 2))

    def test_late_segment_corruption_never_releases_partial_rows(self):
        with self.writer() as (peer, _):
            self.append(peer, 1, 2 * SPAN)
            self.export(1)
            self.export(2)
        with self.sql() as reader:
            self.check_sql(reader, 2 * SPAN)
            with (self.store / "s0000000000000002").open("r+b") as segment:
                segment.seek(80 + 2048)
                segment.write(b"\xff")
            self.error(reader, b"SELECT c1 FROM data LIMIT 1", b"58030")
            self.error(reader, b"SELECT c2 FROM data WHERE c1 > 0", b"42501")
            reader.sendall(query(b"SELECT c0 FROM data LIMIT 1"))
            self.assertEqual(cycle(reader), expected(b"c0", [1]))


if __name__ == "__main__":
    from resident import serve
    from test_generations import LIVE, SPAN, latest, rows, wait_stopped
    from test_hybrid_server import drain
    from test_pgwire import START, cycle, exact, expected, frame, query
    from test_row_server import receive
    from test_updates import connect, packet
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("generations", type=Path)
    args = parser.parse_args()
    compiler, out = args.compiler.resolve(), args.generations.resolve()
    scoped = out / "scoped_updates/program"
    writer_gate = out / "scoped_updates/gate"
    history = out / "sql_history/program"
    online = out / "online/program"
    exporter = out / "export_generation/program"
    export_gate = out / "export_generation/gate"
    native_main(argv=[__file__])
