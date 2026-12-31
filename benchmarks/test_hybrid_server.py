# SPDX-License-Identifier: Apache-2.0
"""Exercise durable single-row Hybrid requests on a bounded loopback server."""

import argparse
from pathlib import Path
import select
import socket
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest

if __package__:
    from .test_hybrid import batch, manifest
    from .test_loader import HEADER, contents
else:
    from test_hybrid import batch, manifest
    from test_loader import HEADER, contents

WIDTH = 1500


def packet(identifier):
    return batch(identifier, [tuple((identifier << 32) + column for column in range(WIDTH))])


def auto_packet(token):
    return HEADER.pack(b"CBA1", WIDTH, 0, 1, 0) + struct.pack(f"<{WIDTH}Q", token, *range(1, WIDTH))


def committed(request, sequence):
    return HEADER.pack(b"CBH1", WIDTH, 0, 1, sequence) + request[HEADER.size:]


def receive(peer):
    reply = bytearray()
    while len(reply) < 8:
        part = peer.recv(8 - len(reply))
        if not part:
            raise EOFError(f"short acknowledgement after {len(reply)} bytes")
        reply.extend(part)
    return struct.unpack("<Q", reply)[0]


def drain(peer):
    """A rejected request must close without even a partial acknowledgement."""
    try:
        return peer.recv(8)
    except ConnectionResetError:
        return b""


@unittest.skipUnless(__name__ == "__main__", "needs native Hybrid server and reader")
class HybridServer(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cb-hybrid-server-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = self.root / "store"
        self.store.mkdir()
        self.wal = self.store / "HYBRID.WAL"
        self.head = self.store / "HYBRID.MANIFEST"
        self.lock = self.store / "HYBRID.WRITER"

    def check_store(self, frames):
        log = b"".join(frames)
        payload = b"".join(frame[HEADER.size:] for frame in frames)
        rows = len(payload) // (WIDTH * 8)
        last = HEADER.unpack_from(frames[-1])[-1]
        self.assertEqual(self.wal.read_bytes(), log)
        self.assertEqual(self.head.read_bytes(), manifest(log, WIDTH, rows, last))
        self.assertEqual(subprocess.check_output([hotreader], cwd=self.store, timeout=30), payload)

    def reject(self, peer, data):
        with socket.create_connection(peer.getpeername(), timeout=10) as other:
            other.sendall(data)
            self.assertEqual(drain(other), b"")

    def test_auto_insert_order_and_retry_across_restart(self):
        requests = [auto_packet(0), auto_packet((1 << 64) - 1)]
        with serve(compiler, hybridserver, self.root) as (first, _):
            with socket.create_connection(first.getpeername(), timeout=10) as second:
                first.sendall(requests[0])
                second.sendall(requests[1])
                # Either peer may win. Each sequence must label its own row in the WAL.
                replies = [(receive(peer), receive(peer)) for peer in (first, second)]
                self.assertIn(sorted(replies), [[(1, 1), (2, 2)], [(1, 2), (2, 2)]])
                frames = [committed(data, seq) for (seq, _), data in sorted(zip(replies, requests))]
                self.check_store(frames)
                conflict = requests[0][:-1] + bytes([requests[0][-1] ^ 1])
                self.reject(first, conflict)
                self.reject(first, packet(3))
                self.reject(first, b"CBA1" + packet(7)[4:])
                second.sendall(requests[0])
                self.assertEqual((receive(second), receive(second)), (replies[0][0], 2))
        with serve(compiler, hybridserver, self.root) as (peer, _):
            before = contents(self.head), contents(self.wal)
            peer.sendall(b"".join(requests))
            for seq, _ in replies:
                self.assertEqual((receive(peer), receive(peer)), (seq, 2))
            self.assertEqual((contents(self.head), contents(self.wal)), before)
            c = auto_packet(10)
            peer.sendall(c + c)
            self.assertEqual([receive(peer) for _ in range(4)], [3, 3, 3, 3])
        self.check_store(frames + [committed(c, 3)])

    def test_concurrent_auto_duplicate_and_storage_failure(self):
        a, b = auto_packet(5), auto_packet(6)
        saved = self.store / "prior"
        observed = []
        children = []
        with self.assertRaisesRegex(RuntimeError, "server exited with 3$"):
            with serve(compiler, hybridserver, self.root, on_start=children.append) as (first, _):
                with socket.create_connection(first.getpeername(), timeout=10) as second:
                    first.sendall(a)
                    second.sendall(a)
                    for peer in (first, second):
                        self.assertEqual((receive(peer), receive(peer)), (1, 1))
                    self.wal.rename(saved)
                    self.wal.mkdir()
                    # Neither peer may receive a successful or partial reply to the failed append.
                    first.sendall(b[:-1])
                    second.sendall(b[:-1])
                    first.sendall(b[-1:])
                    observed.extend(drain(peer) for peer in (first, second))
                    children[0].wait(timeout=10)
        self.assertEqual(observed, [b"", b""])
        self.wal.rmdir()
        saved.rename(self.wal)
        self.check_store([committed(a, 1)])

    def test_auto_mode_refuses_incompatible_history(self):
        req = auto_packet(7)
        for cause, frames in (("skipped batch ID", [committed(req, 2)]),
                              ("duplicate token", [committed(req, 1), committed(req, 2)]),
                              ("multi-row batch", [batch(1, [tuple(range(WIDTH))] * 2)])):
            with self.subTest(cause=cause):
                log = b"".join(frames)
                self.wal.write_bytes(log)
                rows = sum(HEADER.unpack_from(frame)[3] for frame in frames)
                last = HEADER.unpack_from(frames[-1])[-1]
                self.head.write_bytes(manifest(log, WIDTH, rows, last))
                with serve(compiler, hybridserver, self.root) as (peer, _):
                    self.reject(peer, auto_packet(10))
                    peer.sendall(packet(3))
                    self.assertEqual(receive(peer), rows + 1)
                    self.reject(peer, auto_packet(10))
                self.check_store(frames + [packet(3)])

    def test_auto_fills_last_slot_and_retries_at_maximum_log_size(self):
        frames = [committed(auto_packet(i), i) for i in range(1, 256)]
        log = b"".join(frames)
        self.wal.write_bytes(log)
        self.head.write_bytes(manifest(log, WIDTH, 255, 255))
        with serve(compiler, hybridserver, self.root) as (peer, _):
            last = auto_packet(256)
            peer.sendall(last + auto_packet(1))
            self.assertEqual([receive(peer) for _ in range(4)], [256, 256, 1, 256])
            self.reject(peer, auto_packet(257))
            peer.sendall(last)
            self.assertEqual((receive(peer), receive(peer)), (256, 256))
        self.check_store(frames + [committed(last, 256)])

    def test_fragment_pipeline_and_duplicate_across_peers(self):
        a, b, c = map(packet, (10, 20, 30))
        with serve(compiler, hybridserver, self.root) as (slow, _):
            with socket.create_connection(slow.getpeername(), timeout=10) as fast:
                slow.sendall(c[:7])
                fast.sendall(a + b + a)
                self.assertEqual([receive(fast) for _ in range(3)], [1, 2, 2])
                self.assertTrue(self.lock.exists())
                slow.sendall(c[7:-1])
                fast.sendall(b)
                self.assertEqual(receive(fast), 2)
                self.assertFalse(select.select([slow], [], [], 0)[0])
                self.check_store([a, b])
                slow.sendall(c[-1:])
                self.assertEqual(receive(slow), 3)
                fast.sendall(c)
                self.assertEqual(receive(fast), 3)
                self.check_store([a, b, c])
        self.assertFalse(self.lock.exists())

    def test_bad_requests_drop_only_the_offender(self):
        a, b = packet(10), packet(20)
        conflict = a[:-1] + bytes([a[-1] ^ 1])
        with serve(compiler, hybridserver, self.root) as (peer, _):
            peer.sendall(a)
            self.assertEqual(receive(peer), 1)
            before = contents(self.head), contents(self.wal)
            for bad in (conflict, packet(9), b[:-1], b[:7], HEADER.pack(b"CBH2", WIDTH, 0, 1, 20),
                        HEADER.pack(b"CBH1", WIDTH - 1, 0, 1, 20), HEADER.pack(b"CBH1", WIDTH, 1, 1, 20),
                        HEADER.pack(b"CBH1", WIDTH, 0, 2, 20), HEADER.pack(b"CBH1", WIDTH, 0, 1, 0)):
                with self.subTest(prefix=bad[:20], size=len(bad)):
                    with socket.create_connection(peer.getpeername(), timeout=10) as offender:
                        offender.sendall(bad)
                        if bad in (b[:-1], b[:7]):
                            offender.shutdown(socket.SHUT_WR)
                        self.assertEqual(drain(offender), b"")
                    peer.sendall(a)
                    self.assertEqual(receive(peer), 1)
                    self.assertEqual((contents(self.head), contents(self.wal)), before)
            peer.sendall(b)
            self.assertEqual(receive(peer), 2)
        self.check_store([a, b])

    def test_restart_after_kill_preserves_acknowledged_prefix(self):
        a, b, c = map(packet, (1, 3, 5))
        children = []
        with self.assertRaisesRegex(RuntimeError, "server exited with -9$"):
            with serve(compiler, hybridserver, self.root, on_start=children.append) as (peer, _):
                peer.sendall(a + b)
                self.assertEqual([receive(peer), receive(peer)], [1, 2])
                children[0].kill()
        self.check_store([a, b])
        # Only the test supervisor can confirm that the original writer is dead.
        self.assertEqual(children[0].returncode, -9)
        self.lock.unlink()
        self.wal.write_bytes(a + b + packet(4) + c[:-1])
        with serve(compiler, hybridserver, self.root) as (peer, _):
            peer.sendall(a + c + b)
            self.assertEqual([receive(peer) for _ in range(3)], [2, 3, 3])
        self.check_store([a, b, c])

    def test_full_tail_rejects_new_rows_but_retries_survive(self):
        # Seed an existing partial page with a multi-row batch from the CLI format.
        prefix = batch(1, [tuple(range(WIDTH))] * 254)
        a, b = packet(2), packet(3)
        self.wal.write_bytes(prefix + a)
        self.head.write_bytes(manifest(prefix + a, WIDTH, 255, 2))
        with serve(compiler, hybridserver, self.root) as (peer, _):
            peer.sendall(a + b)
            self.assertEqual([receive(peer), receive(peer)], [255, 256])
            self.reject(peer, packet(4))
            peer.sendall(a + b)
            self.assertEqual([receive(peer), receive(peer)], [256, 256])
        self.check_store([prefix, a, b])

    def test_recovery_refuses_damaged_prefix_or_competing_writer(self):
        a = packet(1)
        self.wal.write_bytes(a)
        self.head.write_bytes(manifest(a, WIDTH, 1, 1))
        self.lock.write_bytes(b"busy")
        for cause in ("locked", "corrupt", "missing manifest"):
            with self.subTest(cause=cause):
                if cause == "corrupt":
                    self.lock.unlink()
                    self.wal.write_bytes(a[:-1] + bytes([a[-1] ^ 1]))
                if cause == "missing manifest":
                    self.head.unlink()
                before = {p.name: contents(p) for p in self.store.iterdir()}
                # The supplied listener may disappear before the first connect.
                with self.assertRaisesRegex(RuntimeError, "server exited with 3$"):
                    with serve(compiler, hybridserver, self.root, on_start=lambda child: child.wait(timeout=5)):
                        pass
                self.assertEqual({p.name: contents(p) for p in self.store.iterdir()}, before)

    def test_storage_error_never_acknowledges_next_row(self):
        a, b = packet(1), packet(2)
        saved = self.store / "prior"
        observed = []
        children = []
        with self.assertRaisesRegex(RuntimeError, "server exited with 3$"):
            with serve(compiler, hybridserver, self.root, on_start=children.append) as (peer, _):
                peer.sendall(a)
                self.assertEqual(receive(peer), 1)
                self.wal.rename(saved)
                self.wal.mkdir()
                peer.sendall(b)
                observed.append(drain(peer))
                children[0].wait(timeout=10)
        self.assertEqual(observed, [b""])
        self.wal.rmdir()
        saved.rename(self.wal)
        self.check_store([a])


if __name__ == "__main__":
    from resident import serve
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("compiler", "hybridserver", "hotreader"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    compiler, hybridserver, hotreader = (path.resolve() for path in (args.compiler, args.hybridserver, args.hotreader))
    native_main(argv=[__file__])
