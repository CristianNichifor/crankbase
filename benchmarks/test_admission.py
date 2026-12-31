# SPDX-License-Identifier: Apache-2.0
"""Exercise the opt-in Hybrid server with more TCP peers than request slots."""

import argparse
from contextlib import ExitStack
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest

if __package__:
    from .test_hybrid_server import drain
    from .test_row_server import receive
    from .test_updates import connect, manifest, packet
else:
    from test_hybrid_server import drain
    from test_row_server import receive
    from test_updates import connect, manifest, packet


PEERS = 256
SLOTS = 64
BUSY = (0, 0)


def consumed(peers):
    # These Linux tests use a private loopback listener. Wait for the partial
    # bytes to leave both the client send queue and the server receive queue.
    # An early probe could otherwise race a slower peer for the last slot.
    port = peers[0].getpeername()[1]
    clients = {peer.getsockname()[1] for peer in peers}
    ends = {(port, client) for client in clients} | {(client, port) for client in clients}
    deadline = monotonic() + 10
    while monotonic() < deadline:
        pending = ends.copy()
        for row in Path("/proc/self/net/tcp").read_text().splitlines()[1:]:
            _, local, remote, state, queues, *_ = row.split()
            if state == "01" and queues == "00000000:00000000":
                pending.discard((int(local.split(":")[1], 16), int(remote.split(":")[1], 16)))
        if not pending:
            return
        sleep(0.005)
    raise TimeoutError("partial request bytes did not drain")


@unittest.skipUnless(__name__ == "__main__", "needs native Hybrid admission server")
class Admission(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cb-admission-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = self.root / "store"
        self.store.mkdir()

    def verify(self, rows):
        log = b"".join(packet(key, version, i) for i, (key, version) in enumerate(rows, 1))
        self.assertEqual((self.store / "VERSIONS.WAL").read_bytes(), log)
        self.assertEqual((self.store / "VERSIONS.MANIFEST").read_bytes(), manifest(log, len(rows)))

    def test_idle_and_partial_requests_expire_and_release_slots(self):
        with serve(compiler, server, self.root, places=PEERS) as (idle, _), ExitStack() as stack:
            endpoint = idle.getpeername()
            held = [stack.enter_context(connect(idle)) for _ in range(SLOTS)]
            request = packet(0, 1)
            for peer in held:
                peer.sendall(request[:64])
            consumed(held)
            # Exercise the actual 30-second server deadline, without a test clock.
            idle.settimeout(45)
            self.assertEqual(idle.recv(1), b"")
            for peer in held:
                self.assertEqual(peer.recv(1), b"")
            self.verify([])
            # All slots must be reusable, even the last one.
            fresh = [stack.enter_context(socket.create_connection(endpoint, timeout=10)) for _ in range(SLOTS)]
            for peer in fresh:
                peer.sendall(request[:64])
            consumed(fresh)
            for peer in fresh:
                peer.sendall(request[64:])
                self.assertEqual(receive(peer), (1, 1))
        self.verify([(0, 1)])

    def test_idle_peers_share_request_slots(self):
        with serve(compiler, server, self.root, places=PEERS) as (first, _), ExitStack() as stack:
            peers = [first] + [stack.enter_context(connect(first)) for _ in range(PEERS - 1)]
            # Every connection must obtain a reply while the other 255 stay open.
            for peer in reversed(peers):
                peer.sendall(packet(0, 1))
                self.assertEqual(receive(peer), (1, 1))
            first.sendall(packet(0, 2))
            self.assertEqual(receive(first), (2, 2))
        self.verify([(0, 1), (0, 2)])

    def test_busy_and_partial_disconnect_free_exactly_one_slot(self):
        with serve(compiler, server, self.root, places=PEERS) as (probe, _), ExitStack() as stack:
            held = [stack.enter_context(connect(probe)) for _ in range(SLOTS)]
            frames = [packet(key, 1) for key in range(SLOTS)]
            for peer, frame in zip(held, frames, strict=True):
                peer.sendall(frame[:-1])
            consumed(held)
            probe.sendall(frames[0] * 2)
            self.assertEqual([receive(probe), receive(probe)], [BUSY, BUSY])
            self.verify([])

            held[0].shutdown(socket.SHUT_WR)
            self.assertEqual(held[0].recv(1), b"")
            probe.sendall(frames[0] * 2)
            self.assertEqual([receive(probe), receive(probe)], [(1, 1), (1, 1)])
            # Complete the remaining requests one by one so sequence order is known.
            for i in range(1, SLOTS):
                held[i].sendall(frames[i][-1:])
                self.assertEqual(receive(held[i]), (i + 1, i + 1))
        rows = [(key, 1) for key in range(SLOTS)]
        self.verify(rows)
        with serve(compiler, server, self.root, places=PEERS) as (peer, _):
            peer.sendall(frames[-1] + packet(0, 2))
            self.assertEqual(receive(peer), (SLOTS, SLOTS))
            self.assertEqual(receive(peer), (SLOTS + 1, SLOTS + 1))
        self.verify(rows + [(0, 2)])

    def test_busy_frame_stays_rejected_when_capacity_returns(self):
        with serve(compiler, server, self.root, places=PEERS) as (probe, _), ExitStack() as stack:
            held = [stack.enter_context(connect(probe)) for _ in range(SLOTS)]
            request = packet(1, 1)
            for peer in held:
                peer.sendall(request[:37])
            consumed(held)
            retry = packet(2, 1)
            # A fragmented bad header is rejected even when the pool is full.
            with connect(probe) as bad:
                bad.sendall(retry[:3])
                consumed([bad])
                bad.sendall(b"X" + retry[4:20])
                self.assertEqual(drain(bad), b"")
            probe.sendall(retry[:7])
            consumed([probe])
            held[0].sendall(request[37:])
            self.assertEqual(receive(held[0]), (1, 1))
            probe.sendall(retry[7:] + retry)
            self.assertEqual(receive(probe), BUSY)
            self.assertEqual(receive(probe), (2, 2))
        self.verify([(1, 1), (2, 1)])


if __name__ == "__main__":
    from resident import serve
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("server", type=Path)
    args = parser.parse_args()
    compiler, server = args.compiler.resolve(), args.server.resolve()
    native_main(argv=[__file__])
