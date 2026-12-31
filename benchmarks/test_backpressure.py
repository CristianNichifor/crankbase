# SPDX-License-Identifier: Apache-2.0
"""Exercise the 15 ms pressure policy on a real single-writer socket."""

import argparse
import os
from pathlib import Path
import select
import signal
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest


@unittest.skipUnless(__name__ == "__main__", "needs native pressure servers and a Linux sync gate")
class Backpressure(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cb-pressure-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        store = self.root / "store"
        store.mkdir()
        self.wal = store / "VERSIONS.WAL"
        self.head = store / "VERSIONS.MANIFEST"

    def wait_for_sync(self, child):
        deadline = monotonic() + 10
        while monotonic() < deadline:
            event = os.waitid(os.P_PID, child.pid, os.WSTOPPED | os.WEXITED | os.WNOHANG | os.WNOWAIT)
            if event is not None:
                self.assertEqual((event.si_code, event.si_status), (os.CLD_STOPPED, signal.SIGSTOP))
                return
            sleep(0.005)
        self.fail("writer never stopped inside WAL sync")

    def verify(self, versions):
        log = b"".join(packet(0, version, version) for version in range(1, versions + 1))
        self.assertEqual(self.wal.read_bytes(), log)
        self.assertEqual(self.head.read_bytes(), manifest(log, versions))

    def test_slow_sync_preserves_staged_write_and_sheds_queued_update(self):
        children = []
        queued = packet(0, 2)
        with serve(compiler, gated, self.root, on_start=children.append) as (peer, _):
            peer.sendall(packet(0, 1))
            try:
                self.wait_for_sync(children[0])
                # The first append is visible in the page cache but has not
                # been synced or published. Queue the next frame on that peer.
                self.assertEqual(self.wal.read_bytes(), packet(0, 1, 1))
                self.assertEqual(self.head.read_bytes(), manifest(b"", 0))
                peer.sendall(queued)
                self.assertEqual(select.select([peer], [], [], 0.040)[0], [])
            finally:
                children[0].send_signal(signal.SIGCONT)
            self.assertEqual(receive(peer), (1, 1))
            self.assertEqual(receive(peer), (0, 0))
            self.verify(1)
            sleep(0.050)
            peer.sendall(queued)
            self.assertEqual(receive(peer), (2, 2))
        self.verify(2)
        with serve(compiler, pressure, self.root) as (peer, _):
            peer.sendall(queued)
            self.assertEqual(receive(peer), (2, 2))
        self.verify(2)

    def test_aged_partial_request_is_rejected_without_using_a_sequence(self):
        request = packet(0, 1)
        with serve(compiler, pressure, self.root) as (peer, _):
            peer.sendall(request[:64])
            consumed([peer])
            sleep(0.040)
            peer.sendall(request[64:])
            self.assertEqual(receive(peer), (0, 0))
            self.verify(0)
            sleep(0.050)
            peer.sendall(request)
            self.assertEqual(receive(peer), (1, 1))
        self.verify(1)


if __name__ == "__main__":
    from resident import serve
    from test_admission import consumed
    from test_row_server import receive
    from test_updates import manifest, packet
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("compiler", "gated", "pressure"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    compiler, gated, pressure = args.compiler.resolve(), args.gated.resolve(), args.pressure.resolve()
    native_main(argv=[__file__])
