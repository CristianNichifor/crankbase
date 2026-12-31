# SPDX-License-Identifier: Apache-2.0
"""Check CBJ2 loopback replies against exact journal bytes, including uncertain writes."""

import argparse
from contextlib import ExitStack
import os
from pathlib import Path
import signal
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest
from unittest.mock import patch


@unittest.skipUnless(__name__ == "__main__", "needs native journal and legacy writers plus a sync gate")
class JournalServer(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cb-journal-server-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = self.root / "store"
        self.store.mkdir()
        self.log = self.store / "JOURNAL"
        self.lock = self.store / "VERSIONS.WRITER"

    def refuse(self, program):
        before = {p.name: p.read_bytes() for p in self.store.iterdir()}
        with self.assertRaisesRegex(RuntimeError, "server exited with 3$"):
            with serve(compiler, program, self.root, on_start=lambda child: child.wait(timeout=10)):
                pass
        self.assertEqual({p.name: p.read_bytes() for p in self.store.iterdir()}, before)

    def verify(self, expected):
        self.assertTrue(self.log.read_bytes() == expected, "CBJ2 journal differs from assigned groups")
        self.assertEqual(list(self.store.iterdir()), [self.log])

    def test_group_watermarks_match_exact_frames_and_recovered_retries(self):
        expected = bytearray()
        with serve(compiler, server, self.root, places=64) as (first, _), ExitStack() as stack:
            peers = [first] + [stack.enter_context(connect(first)) for _ in range(63)]
            for version in (1, 2):
                for key, peer in enumerate(peers):
                    peer.sendall(packet(key, version))
                # Readiness varies. Reconstruct the on-disk groups from the
                # assigned sequences and verify every reported group boundary.
                replies = sorted((*receive(peer), key) for key, peer in enumerate(peers))
                start = 64 * (version - 1) + 1
                end = start - 1
                rows = []
                for i, (sequence, high, key) in enumerate(replies, start):
                    self.assertEqual(sequence, i)
                    if not rows:
                        self.assertLessEqual(sequence, high)
                        self.assertLessEqual(high, 64 * version)
                        end = high
                    self.assertEqual(high, end)
                    rows.append(packet(key, version, sequence))
                    if sequence == end:
                        expected.extend(group(sequence - len(rows) + 1, rows))
                        rows.clear()
                self.assertFalse(rows)
                self.assertTrue(self.log.read_bytes() == expected)
        self.verify(expected)
        with serve(compiler, server, self.root) as (peer, _):
            for sequence, _, key in replies:
                peer.sendall(packet(key, 2))
                self.assertEqual(receive(peer), (sequence, 128))
            self.assertTrue(self.log.read_bytes() == expected)
            peer.sendall(packet(63, 3))
            self.assertEqual(receive(peer), (129, 129))
        self.verify(expected + group(129, [packet(63, 3, 129)]))

    def test_duplicates_conflicts_and_fragmented_requests(self):
        with serve(compiler, server, self.root) as (peer, _), connect(peer) as other:
            request = packet(7, 1)
            peer.sendall(request[:7])
            other.sendall(request)
            self.assertEqual(receive(other), (1, 1))
            peer.sendall(request[7:] + packet(7, 2) * 2)
            self.assertEqual([receive(peer) for _ in range(3)], [(1, 1), (2, 2), (2, 2)])
            for bad in (request, flip(packet(7, 2), len(request) - 1), packet(7, 4), packet(64, 1)):
                with connect(peer) as offender:
                    offender.sendall(bad)
                    self.assertEqual(drain(offender), b"")
            other.sendall(packet(7, 2))
            self.assertEqual(receive(other), (2, 2))
        self.verify(group(1, [packet(7, 1, 1)]) + group(2, [packet(7, 2, 2)]))

    def test_lock_and_cross_format_exclusion(self):
        with serve(compiler, server, self.root) as (peer, _):
            peer.sendall(packet(1, 1))
            self.assertEqual(receive(peer), (1, 1))
            self.assertTrue(self.lock.exists())
            self.refuse(server)
            self.refuse(legacy)
        self.refuse(legacy)
        for name in ("VERSIONS.WAL", "VERSIONS.MANIFEST", "TRIAL.HEAD"):
            with self.subTest(name=name):
                path = self.store / name
                path.touch()
                self.refuse(server)
                path.unlink()
        self.verify(group(1, [packet(1, 1, 1)]))
        self.log.unlink()
        with serve(compiler, legacy, self.root) as (peer, _):
            peer.sendall(packet(1, 1))
            self.assertEqual(receive(peer), (1, 1))
        self.refuse(server)

    def test_bad_prefix_or_suffix_is_never_repaired(self):
        first = group(1, [packet(1, 1, 1)])
        second = group(2, [packet(1, 2, 2)])
        for data in (legacy_group(1, [packet(1, 1, 1)]), first + legacy_group(2, [packet(1, 2, 2)]),
                     flip(first, 200) + second, first + flip(second, 100), first + second[:1],
                     first + second[:24], first + second[:-1], first + group(2, [packet(1, 3, 2)]),
                     first + group(3, [packet(1, 2, 3)])):
            with self.subTest(size=len(data)):
                self.log.write_bytes(data)
                self.refuse(server)

    def test_kill_after_ack_requires_lock_clearance_and_preserves_retry(self):
        children = []
        with self.assertRaisesRegex(RuntimeError, "server exited with -9$"):
            with serve(compiler, server, self.root, on_start=children.append) as (peer, _):
                peer.sendall(packet(1, 1))
                self.assertEqual(receive(peer), (1, 1))
                children[0].kill()
        self.assertEqual(children[0].returncode, -signal.SIGKILL)
        self.refuse(server)
        self.lock.unlink()  # The supervisor has reaped the sole writer.
        with serve(compiler, server, self.root) as (peer, _):
            peer.sendall(packet(1, 1))
            self.assertEqual(receive(peer), (1, 1))
        self.verify(group(1, [packet(1, 1, 1)]))

    def interrupt(self, fault):
        children = []
        trace = self.root / "trace"
        status = -signal.SIGKILL if fault == "tear" else 3
        with patch.dict(os.environ, CB_JOURNAL_FAULT=fault), trace.open("wb") as sink:
            with self.assertRaisesRegex(RuntimeError, f"server exited with {status}$"):
                with serve(compiler, gate, self.root, on_start=children.append, stderr=sink) as (peer, _):
                    child = children[0]
                    peer.sendall(packet(2, 1))
                    self.assertEqual(receive(peer), (1, 1))
                    peer.sendall(packet(2, 2))
                    if fault == "tear":
                        try:
                            deadline = monotonic() + 10
                            while monotonic() < deadline:
                                event = os.waitid(os.P_PID, child.pid, os.WSTOPPED | os.WNOHANG | os.WNOWAIT)
                                if event is not None:
                                    break
                                sleep(0.005)
                        finally:
                            child.kill()
                    child.wait(timeout=10)
                    response = drain(peer)
        self.assertEqual(children[0].returncode, status)
        self.assertEqual(response, b"")
        self.assertEqual(trace.read_bytes(), b"" if fault == "tear" else b"EIO")
        if fault == "tear":
            self.assertIsNotNone(event)
            self.assertEqual((event.si_code, event.si_status), (os.CLD_STOPPED, signal.SIGSTOP))

    def test_torn_second_append_never_replies_or_repairs(self):
        self.interrupt("tear")
        self.lock.unlink()
        first = group(1, [packet(2, 1, 1)])
        second = group(2, [packet(2, 2, 2)])
        self.verify(first + second[:len(second)//2 + 1])
        self.refuse(server)

    def test_failed_second_sync_requires_reopen_and_idempotent_retry(self):
        self.interrupt("sync")
        # A complete second group can remain visible after EIO. Reopen
        # validates and syncs it before allowing a retry to observe it.
        expected = group(1, [packet(2, 1, 1)]) + group(2, [packet(2, 2, 2)])
        self.verify(expected)
        with serve(compiler, server, self.root) as (peer, _):
            peer.sendall(packet(2, 2) + packet(2, 3))
            self.assertEqual([receive(peer), receive(peer)], [(2, 2), (3, 3)])
        self.verify(expected + group(3, [packet(2, 3, 3)]))


if __name__ == "__main__":
    from resident import serve
    from test_hybrid_server import drain
    from test_journal import flip, group as legacy_group
    from test_journal64 import group
    from test_row_server import receive
    from test_updates import connect, packet
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("compiler", "server", "gate", "legacy"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    compiler, server, gate, legacy = (path.resolve() for path in
                                       (args.compiler, args.server, args.gate, args.legacy))
    native_main(argv=[__file__])
