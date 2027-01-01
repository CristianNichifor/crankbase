# SPDX-License-Identifier: Apache-2.0
"""Exercise capped online CBU1 admission, fragmented peers and durable retry."""

import argparse
from contextlib import ExitStack
import os
from pathlib import Path
import select
import signal
import socket
from tempfile import TemporaryDirectory
from time import sleep
import unittest
from unittest.mock import patch


BUSY = 2**64 - 1


@unittest.skipUnless(__name__ == "__main__", "needs native bounded online writers")
class Intake(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cb-intake-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = self.root / "store"
        self.store.mkdir()
        self.wal = self.store / "j0000000000000001"

    def update(self, peer, frame, expected):
        for _ in range(10):
            peer.sendall(frame)
            reply = receive(peer)
            if reply[0] != BUSY:
                self.assertEqual(reply, expected)
                return
            sleep(0.030)
        self.fail("admission did not recover")

    def cohort(self, cap):
        children = []
        server = binaries[cap]
        frames = [packet(key, 1) for key in range(64)]
        with serve(compiler, server, self.root, places=64, on_start=children.append) as (first, _), ExitStack() as stack:
            peers = [first] + [stack.enter_context(connect(first)) for _ in range(63)]
            # Ensure all sockets are accepted. Queue the entire wave before
            # resuming the writer so a single turn can observe all peers.
            for peer in peers:
                peer.sendall(LIVE)
                self.assertEqual(receive(peer), (0, 0))
            children[0].send_signal(signal.SIGSTOP)
            try:
                wait_stopped(children[0])
                for peer, frame in zip(peers, frames, strict=True):
                    peer.sendall(frame)
            finally:
                children[0].send_signal(signal.SIGCONT)
            replies = [receive(peer) for peer in peers]
            committed = sorted((seq, key) for key, (seq, _) in enumerate(replies) if seq != BUSY)
            self.assertEqual([seq for seq, _ in committed], list(range(1, cap + 1)))
            self.assertEqual({high for _, high in replies}, {cap})
            expected = group(1, [packet(key, 1, seq) for seq, key in committed])
            self.assertTrue(self.wal.read_bytes() == expected)
            seq, key = committed[0]
            self.update(peers[key], frames[key], (seq, cap))
            count = cap
            for key, (seq, _) in enumerate(replies):
                if seq == BUSY:
                    count += 1
                    self.update(peers[key], frames[key], (count, count))
                    expected += group(count, [packet(key, 1, count)])
                    replies[key] = count, count
            self.assertTrue(self.wal.read_bytes() == expected)
        with serve(compiler, server, self.root) as (peer, _):
            for key, (seq, _) in enumerate(replies):
                self.update(peer, frames[key], (seq, 64))
        self.assertTrue(self.wal.read_bytes() == expected)

    def test_sixteen_reservations(self):
        self.cohort(16)

    def test_thirty_two_reservations(self):
        self.cohort(32)

    def test_sixty_four_reservations(self):
        self.cohort(64)

    def test_partial_header_and_payload_expire_without_publication(self):
        frame = packet(1, 1)
        with serve(compiler, binaries[16], self.root) as (peer, _):
            for request, prefix, code in ((frame, 3, BUSY), (frame, 200, BUSY), (LIVE, 4, 65)):
                peer.sendall(request[:prefix])
                consumed([peer])
                sleep(0.030)
                peer.sendall(request[prefix:])
                self.assertEqual(receive(peer), (code, 0))
                self.assertEqual(self.wal.read_bytes(), b"")
            self.update(peer, frame, (1, 1))
            sleep(0.030)
            peer.sendall(LIVE)
            self.assertEqual(receive(peer), (1, 1))
            payload = bytearray()
            while len(payload) < len(frame):
                chunk = peer.recv(len(frame) - len(payload))
                self.assertTrue(chunk)
                payload.extend(chunk)
            self.assertTrue(payload == packet(1, 1, 1))

    def test_disconnect_and_invalid_requests_release_reservations(self):
        with serve(compiler, binaries[16], self.root) as (peer, _):
            for i in range(21):
                with connect(peer) as bad:
                    request = (b"BAD!" + LIVE[4:], packet(64, 1), LIVE[:4])[i % 3]
                    bad.sendall(request)
                    bad.shutdown(socket.SHUT_WR)
                    self.assertEqual(drain(bad), b"")
            self.update(peer, packet(0, 1), (1, 1))
        self.assertTrue(self.wal.read_bytes() == group(1, [packet(0, 1, 1)]))

    def test_slow_sync_never_sheds_an_admitted_write(self):
        children = []
        with patch.dict(os.environ, CB_GENERATION_FAULT="SP"):
            with serve(compiler, gate, self.root, on_start=children.append) as (peer, _):
                peer.sendall(packet(0, 1))
                try:
                    wait_stopped(children[0])
                    peer.sendall(packet(0, 2))
                    self.assertEqual(select.select([peer], [], [], 0.040)[0], [])
                finally:
                    children[0].send_signal(signal.SIGCONT)
                self.assertEqual(receive(peer), (1, 1))
                self.assertEqual(receive(peer), (BUSY, 1))
        committed = group(1, [packet(0, 1, 1)])
        self.assertTrue(self.wal.read_bytes() == committed)
        with serve(compiler, binaries[16], self.root) as (peer, _):
            self.update(peer, packet(0, 1), (1, 1))
            self.update(peer, packet(0, 2), (2, 2))
        self.assertTrue(self.wal.read_bytes() == committed + group(2, [packet(0, 2, 2)]))


if __name__ == "__main__":
    from resident import serve
    from test_admission import consumed
    from test_generations import LIVE, wait_stopped
    from test_hybrid_server import drain
    from test_journal64 import group
    from test_row_server import receive
    from test_updates import connect, packet
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    compiler = args.compiler.resolve()
    binaries = {n: args.directory.resolve() / f"intake{n}" / "program" for n in (16, 32, 64)}
    gate = args.directory.resolve() / "intake16" / "gate"
    native_main(argv=[__file__])
