# SPDX-License-Identifier: Apache-2.0
"""Verify normal, unsupported and failed data-only barriers on real TCP writes."""

from contextlib import ExitStack
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


@unittest.skipUnless(__name__ == "__main__", "needs native data-sync and full-sync servers")
class JournalData(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cb-data-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = self.root / "store"
        self.store.mkdir()
        self.trace = self.root / "trace"

    def verify_log(self, n):
        self.assertEqual(list(self.store.iterdir()), [self.store / "JOURNAL"])
        expected = b"".join(group(i, [packet(7, i, i)]) for i in range(1, n + 1))
        self.assertTrue((self.store / "JOURNAL").read_bytes() == expected)

    def send(self, peer, version):
        peer.sendall(packet(7, version))
        self.assertEqual(receive(peer), (version, version))

    def test_default_and_data_interoperate_both_directions(self):
        for n, binary, sync in ((1, full, b"F"), (2, data, b"S"), (3, full, b"F")):
            with self.trace.open("wb") as sink, serve(compiler, binary, self.root, stderr=sink) as (peer, _):
                if n > 1:
                    self.send(peer, n - 1)
                self.send(peer, n)
                self.send(peer, n)
            self.assertEqual(self.trace.read_bytes(), b"FD" + (b"A" if n > 1 else b"") + b"W" + sync + b"AA")
            self.verify_log(n)

    def test_one_data_barrier_per_observed_group(self):
        expected = bytearray()
        barriers = 0
        with self.trace.open("wb") as sink, serve(compiler, data, self.root, places=64, stderr=sink) as (first, _), ExitStack() as stack:
            peers = [first] + [stack.enter_context(connect(first)) for _ in range(63)]
            for key, peer in enumerate(peers):
                peer.sendall(packet(key, 1))
            replies = sorted((*receive(peer), key) for key, peer in enumerate(peers))
            rows = []
            for n, (sequence, high, key) in enumerate(replies, 1):
                self.assertEqual(sequence, n)
                if not rows:
                    self.assertTrue(sequence <= high <= len(peers))
                    end = high
                self.assertEqual(high, end)
                rows.append(packet(key, 1, sequence))
                if sequence == end:
                    expected.extend(group(sequence - len(rows) + 1, rows))
                    barriers += 1
                    rows.clear()
            self.assertFalse(rows)
        self.assertTrue((self.store / "JOURNAL").read_bytes() == expected)
        trace = self.trace.read_bytes()
        self.assertEqual(trace.replace(b"A", b""), b"FD" + b"WS" * barriers)
        self.assertEqual(trace.count(b"A"), len(peers))

    def test_interrupt_and_unsupported_fallback(self):
        for fault, events in (("interrupt", b"iS"), ("unsupported", b"uF"),
                              ("missing", b"uF"), ("invalid", b"uF")):
            with self.subTest(fault=fault), patch.dict(os.environ, CB_DATA_FAULT=fault):
                with self.trace.open("wb") as sink, serve(compiler, data, self.root, stderr=sink) as (peer, _):
                    self.send(peer, 1)
                    self.send(peer, 2)
                self.assertEqual(self.trace.read_bytes(), b"FDWSAW" + events + b"A")
                self.verify_log(2)
                (self.store / "JOURNAL").unlink()

    def test_failed_barrier_stops_before_reply_and_retry_is_idempotent(self):
        for fault, events in (("data", b"e"), ("fallback", b"uf")):
            with self.subTest(fault=fault):
                children = []
                with patch.dict(os.environ, CB_DATA_FAULT=fault), self.trace.open("wb") as sink:
                    with self.assertRaisesRegex(RuntimeError, "server exited with 3$"):
                        with serve(compiler, data, self.root, stderr=sink, on_start=children.append) as (peer, _):
                            self.send(peer, 1)
                            peer.sendall(packet(7, 2))
                            children[0].wait(timeout=10)
                            self.assertEqual(drain(peer), b"")
                self.assertEqual(self.trace.read_bytes(), b"FDWSAW" + events)
                self.verify_log(2)
                with self.trace.open("wb") as sink, serve(compiler, data, self.root, stderr=sink) as (peer, _):
                    self.send(peer, 2)
                    self.send(peer, 3)
                self.assertEqual(self.trace.read_bytes(), b"FDAWSA")
                self.verify_log(3)
                (self.store / "JOURNAL").unlink()

    def test_startup_file_and_directory_errors_refuse_service(self):
        with serve(compiler, release, self.root) as (peer, _):
            self.send(peer, 1)
        for fault, events in (("startup", b"f"), ("directory", b"Fd")):
            with self.subTest(fault=fault), patch.dict(os.environ, CB_DATA_FAULT=fault):
                with self.trace.open("wb") as sink, self.assertRaisesRegex(RuntimeError, "server exited with 3$"):
                    with serve(compiler, data, self.root, stderr=sink, on_start=lambda child: child.wait(timeout=10)):
                        pass
                self.assertEqual(self.trace.read_bytes(), events)
                self.verify_log(1)


if __name__ == "__main__":
    from resident import serve
    from test_hybrid_server import drain
    from test_journal64 import group
    from test_row_server import receive
    from test_updates import connect, packet
    from unit_report import native_main

    compiler, build = (Path(arg).resolve() for arg in sys.argv[1:])
    full = build / "journal_server/data_gate"
    data = build / "journal_data/data_gate"
    release = build / "journal_data/program"
    native_main(argv=[__file__])
