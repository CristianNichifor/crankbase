# SPDX-License-Identifier: Apache-2.0
"""Exercise ordered key versions, group publication and recovery over loopback."""

import argparse
from contextlib import ExitStack
from pathlib import Path
import select
import socket
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest

if __package__:
    from .test_hybrid_server import drain
    from .test_loader import HEADER, contents
    from .test_row import checksum, word
    from .test_row_server import receive
else:
    from test_hybrid_server import drain
    from test_loader import HEADER, contents
    from test_row import checksum, word
    from test_row_server import receive


WIDTH = 1500
KEYS = 64
SIZE = HEADER.size + WIDTH * 8
VALUES = struct.Struct(f"<{WIDTH}Q")


def packet(key, version, sequence=0):
    cells = [key, version] + [(key << 48) + (version << 16) + c for c in range(2, WIDTH)]
    return HEADER.pack(b"CBU1", WIDTH, 0, 1, sequence) + VALUES.pack(*cells)


def manifest(log, count):
    body = struct.pack("<7Q", 0x314D5643, 1, count * SIZE, WIDTH, count, KEYS, checksum(log))
    return body + word(checksum(body))


def export(frames):
    return HEADER.pack(b"CBI1", WIDTH, 0, len(frames), 1) + b"".join(f[HEADER.size:] for f in frames)


def connect(peer):
    return socket.create_connection(peer.getpeername(), timeout=10)


@unittest.skipUnless(__name__ == "__main__", "needs native Hybrid updates server and current reader")
class Updates(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cb-updates-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = self.root / "store"
        self.store.mkdir()
        self.wal = self.store / "VERSIONS.WAL"
        self.head = self.store / "VERSIONS.MANIFEST"
        self.lock = self.store / "VERSIONS.WRITER"

    def read(self, expected, exported=None):
        for program, answer in ((current, expected), (archive, exported)):
            result = subprocess.run([program], cwd=self.store, capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 1 if answer is None else 0, result.stderr[:240])
            self.assertEqual(result.stdout, b"" if answer is None else answer)

    def verify_views(self, history):
        frames = [packet(key, version, i) for i, (key, version) in enumerate(history, 1)]
        latest = {key: data for (key, _), data in zip(history, frames, strict=True)}
        self.read(b"".join(latest[key] for key in sorted(latest)), export(frames))

    def verify(self, history):
        frames = [packet(key, version, i) for i, (key, version) in enumerate(history, 1)]
        log = b"".join(frames)
        self.assertEqual(self.wal.read_bytes(), log)
        self.assertEqual(self.head.read_bytes(), manifest(log, len(frames)))
        self.verify_views(history)

    def expect_refusal(self):
        before = {p.name: contents(p) for p in self.store.iterdir()}
        with self.assertRaisesRegex(RuntimeError, "server exited with 3$"):
            with serve(compiler, updates, self.root, on_start=lambda child: child.wait(timeout=10)):
                pass
        self.assertEqual({p.name: contents(p) for p in self.store.iterdir()}, before)

    def test_fragment_pipeline_latest_retry_and_restart(self):
        a, b, c = packet(63, 1), packet(63, 2), packet(0, 1)
        with serve(compiler, updates, self.root) as (first, _), connect(first) as other:
            first.sendall(a[:7])
            other.sendall(c)
            self.assertEqual(receive(other), (1, 1))
            self.verify([(0, 1)])
            first.sendall(a[7:-1])
            other.sendall(c)
            self.assertEqual(receive(other), (1, 1))
            self.assertFalse(select.select([first], [], [], 0)[0])
            first.sendall(a[-1:] + b + b + c)
            self.assertEqual([receive(first) for _ in range(4)], [(2, 2), (3, 3), (3, 3), (1, 3)])
            self.verify([(0, 1), (63, 1), (63, 2)])
        before = contents(self.wal), contents(self.head)
        with serve(compiler, updates, self.root) as (peer, _):
            peer.sendall(b + c)
            self.assertEqual([receive(peer), receive(peer)], [(3, 3), (1, 3)])
            self.assertEqual((contents(self.wal), contents(self.head)), before)
            peer.sendall(packet(0, 2))
            self.assertEqual(receive(peer), (4, 4))
        self.verify([(0, 1), (63, 1), (63, 2), (0, 2)])

    def test_all_keys_cross_one_page(self):
        history = []
        with serve(compiler, updates, self.root, places=KEYS) as (first, _), ExitStack() as stack:
            peers = [first] + [stack.enter_context(connect(first)) for _ in range(KEYS - 1)]
            for version in range(1, 5):
                for key, peer in enumerate(peers):
                    peer.sendall(packet(key, version))
                # Readiness order may differ from key order. The reply for each
                # key must identify exactly its own WAL record and commit group.
                results = sorted((*receive(peer), key) for key, peer in enumerate(peers))
                high = len(history)
                for seq, end, key in results:
                    self.assertEqual(seq, len(history) + 1)
                    if seq > high:
                        self.assertLessEqual(seq, end)
                        self.assertLessEqual(end, version * KEYS)
                        high = end
                    self.assertEqual(end, high)
                    history.append((key, version))
            first.sendall(packet(0, 5))
            self.assertEqual(receive(first), (257, 257))
            history.append((0, 5))
        self.verify(history)
        with serve(compiler, updates, self.root) as (peer, _):
            peer.sendall(packet(0, 5) + packet(63, 5))
            self.assertEqual([receive(peer), receive(peer)], [(257, 257), (258, 258)])
        self.verify(history + [(63, 5)])

    def test_pipelined_retries_across_peers_with_unread_replies(self):
        # Each peer owns a key. Hold back the first peer's reads until the
        # others finish. No particular readiness order or batch size is required.
        history = {}
        with serve(compiler, updates, self.root) as (first, _), ExitStack() as stack:
            peers = [first] + [stack.enter_context(connect(first)) for _ in range(3)]
            versions = range(1, 9)
            for key, peer in enumerate(peers):
                peer.sendall(b"".join(packet(key, version) * 2 for version in versions))
            groups = {}
            total = len(peers) * len(versions)
            for key in reversed(range(len(peers))):
                peer = peers[key]
                prior = 0
                for version in versions:
                    sequence, high = receive(peer)
                    self.assertLess(prior, sequence)
                    self.assertLessEqual(sequence, high)
                    self.assertLessEqual(high, total)
                    self.assertNotIn(sequence, history)
                    history[sequence] = (key, version)
                    groups[sequence] = high
                    retry, prior = receive(peer)
                    self.assertEqual(retry, sequence)
                    self.assertLessEqual(high, prior)
                    # A returned watermark must already be published. Later
                    # commits may have replaced the manifest in the meantime.
                    self.assertLessEqual(prior, struct.unpack("<8Q", self.head.read_bytes())[4])
            high = 0
            for sequence in range(1, total + 1):
                if sequence > high:
                    high = groups[sequence]
                self.assertEqual(groups[sequence], high)
            latest = packet(0, versions[-1])
            first.sendall(latest + latest[:-1] + bytes([latest[-1] ^ 1]))
            original = next(i for i, kv in history.items() if kv == (0, versions[-1]))
            self.assertEqual(receive(first), (original, total))
            self.assertEqual(drain(first), b"")
            peers[1].sendall(packet(1, versions[-1] + 1))
            self.assertEqual(receive(peers[1]), (total + 1, total + 1))
        self.verify([history[i] for i in range(1, total + 1)] + [(1, versions[-1] + 1)])

    def test_simultaneous_identical_requests_and_conflicts(self):
        with serve(compiler, updates, self.root) as (a, _), connect(a) as b:
            for version in (1, 2):
                request = packet(7, version)
                a.sendall(request)
                b.sendall(request)
                self.assertEqual(receive(a), (version, version))
                self.assertEqual(receive(b), (version, version))
            request = packet(7, 3)
            a.sendall(request)
            b.sendall(request[:-1] + bytes([request[-1] ^ 1]))
            replies = []
            for client in (a, b):
                raw = bytearray()
                while len(raw) < 16:
                    try:
                        part = client.recv(16 - len(raw))
                    except ConnectionResetError:
                        break
                    if not part:
                        break
                    raw.extend(part)
                replies.append(bytes(raw))
            self.assertCountEqual(replies, [b"", word(3) * 2])
            winner = request if replies[0] else request[:-1] + bytes([request[-1] ^ 1])
            record = HEADER.pack(b"CBU1", WIDTH, 0, 1, 3) + winner[HEADER.size:]
            log = packet(7, 1, 1) + packet(7, 2, 2) + record
            self.assertEqual(self.wal.read_bytes(), log)
            self.assertEqual(self.head.read_bytes(), manifest(log, 3))
            self.read(record, export([packet(7, 1, 1), packet(7, 2, 2), record]))

    def test_invalid_request_closes_only_its_peer(self):
        a, b = packet(3, 1), packet(3, 2)
        with serve(compiler, updates, self.root) as (peer, _):
            peer.sendall(a + b)
            self.assertEqual([receive(peer), receive(peer)], [(1, 1), (2, 2)])
            before = contents(self.wal), contents(self.head)
            bad = [a, b[:-1] + bytes([b[-1] ^ 1]), packet(3, 0), packet(3, 4), packet(5, 2),
                   packet(64, 1), packet(3, 3, 3), b[:-1], b[:7], b"CBA1" + b[4:], b"CBH1" + b[4:]]
            bad.extend(HEADER.pack(b"CBU1", w, flags, count, 0)
                       for w, flags, count in ((1499, 0, 1), (1500, 1, 1), (1500, 0, 2)))
            for index, data in enumerate(bad):
                with self.subTest(case=index), connect(peer) as offender:
                    offender.sendall(data)
                    if data in (b[:-1], b[:7]):
                        offender.shutdown(socket.SHUT_WR)
                    self.assertEqual(drain(offender), b"")
                    peer.sendall(b)
                    self.assertEqual(receive(peer), (2, 2))
                    self.assertEqual((contents(self.wal), contents(self.head)), before)
            peer.sendall(packet(3, 3))
            self.assertEqual(receive(peer), (3, 3))
        self.verify([(3, 1), (3, 2), (3, 3)])

    def test_ack_survives_kill_and_torn_suffix(self):
        children = []
        with self.assertRaisesRegex(RuntimeError, "server exited with -9$"):
            with serve(compiler, updates, self.root, on_start=children.append) as (peer, _):
                peer.sendall(packet(8, 1) + packet(8, 2))
                self.assertEqual([receive(peer), receive(peer)], [(1, 1), (2, 2)])
                children[0].kill()
        self.assertEqual(children[0].returncode, -9)
        self.verify([(8, 1), (8, 2)])
        self.expect_refusal()
        self.lock.unlink()  # The test supervisor has reaped the sole writer.
        with self.wal.open("ab") as output:
            output.write(packet(2, 1, 3) + packet(8, 3, 4)[:-1])
        self.verify_views([(8, 1), (8, 2)])
        with serve(compiler, updates, self.root) as (peer, _):
            peer.sendall(packet(8, 2) + packet(8, 3))
            self.assertEqual([receive(peer), receive(peer)], [(2, 2), (3, 3)])
        self.verify([(8, 1), (8, 2), (8, 3)])

    def test_reject_bad_history_even_with_matching_hashes(self):
        first = packet(2, 1, 1)
        for label, second in (
            ("sequence gap", packet(2, 2, 3)), ("replayed sequence", packet(2, 2, 1)),
            ("version gap", packet(2, 3, 2)), ("invalid initial version", packet(4, 2, 2)),
            ("duplicate version", packet(2, 1, 2)), ("zero version", packet(2, 0, 2)),
            ("key out of range", packet(KEYS, 1, 2)),
            ("invalid flags", HEADER.pack(b"CBU1", WIDTH, 1, 1, 2) + first[HEADER.size:]),
            ("wrong magic", b"CBH1" + packet(2, 2, 2)[4:]),
        ):
            with self.subTest(label=label):
                self.wal.write_bytes(first + second)
                self.head.write_bytes(manifest(first + second, 2))
                self.read(None)
                self.expect_refusal()

    def test_damage_to_overwritten_value_invalidates_both_views(self):
        log = packet(1, 1, 1) + packet(1, 2, 2)
        self.head.write_bytes(manifest(log, 2))
        self.wal.write_bytes(log[:200] + bytes([log[200] ^ 1]) + log[201:])
        self.read(None)
        self.expect_refusal()

    def test_empty_and_damaged_committed_files(self):
        self.wal.write_bytes(b"")
        self.head.write_bytes(manifest(b"", 0))
        self.read(b"")
        log = packet(1, 1, 1)
        head = manifest(log, 1)
        for label, data, header in (
            ("short WAL", log[:-1], head), ("changed payload", log[:-1] + b"\xff", head),
            ("bad manifest", log, head[:-1]), ("trailing manifest", log, head + b"\0"),
            ("past limit", log, manifest(log, 65_537)), ("missing manifest", log, None),
        ):
            with self.subTest(label=label):
                self.wal.write_bytes(data)
                if header is None:
                    self.head.unlink()
                else:
                    self.head.write_bytes(header)
                self.read(None)
                self.expect_refusal()

    def test_manifest_replace_failure_with_pipelined_retry_never_replies(self):
        # Force failure after WAL sync, before the manifest can be replaced.
        saved = self.store / "saved"
        children = []
        replies = []
        with self.assertRaisesRegex(RuntimeError, "server exited with 3$"):
            with serve(compiler, updates, self.root, on_start=children.append) as (peer, _):
                peer.sendall(packet(0, 1))
                self.assertEqual(receive(peer), (1, 1))
                self.head.rename(saved)
                self.head.mkdir()
                peer.sendall(packet(0, 2) * 2)
                replies.append(drain(peer))
                children[0].wait(timeout=10)
        self.assertEqual(replies, [b""])
        self.assertEqual(self.wal.read_bytes(), packet(0, 1, 1) + packet(0, 2, 2))
        self.head.rmdir()
        saved.rename(self.head)
        self.verify_views([(0, 1)])
        with serve(compiler, updates, self.root) as (peer, _):
            peer.sendall(packet(1, 1) * 2)
            self.assertEqual([receive(peer), receive(peer)], [(2, 2), (2, 2)])
        self.verify([(0, 1), (1, 1)])

    def test_failed_publication_never_replies(self):
        saved = self.store / "saved"
        children = []
        replies = []
        with self.assertRaisesRegex(RuntimeError, "server exited with 3$"):
            with serve(compiler, updates, self.root, on_start=children.append) as (peer, _):
                peer.sendall(packet(0, 1))
                self.assertEqual(receive(peer), (1, 1))
                self.wal.rename(saved)
                self.wal.mkdir()
                peer.sendall(packet(0, 2))
                replies.append(drain(peer))
                children[0].wait(timeout=10)
        self.assertEqual(replies, [b""])
        self.wal.rmdir()
        saved.rename(self.wal)
        self.verify([(0, 1)])


if __name__ == "__main__":
    from resident import serve
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("compiler", "updates", "current", "archive"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    compiler, updates, current, archive = (path.resolve() for path in
                                            (args.compiler, args.updates, args.current, args.archive))
    native_main(argv=[__file__])
