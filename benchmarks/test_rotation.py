# SPDX-License-Identifier: Apache-2.0
"""Verify offline CBJ2 rotation, immutable PAX history and restart after interrupted publication."""

import argparse
import hashlib
import os
from pathlib import Path
import signal
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest


def fingerprints(store):
    return {path.name: hashlib.sha256(path.read_bytes()).digest() for path in store.iterdir()}


@unittest.skipUnless(__name__ == "__main__", "needs native journal writer, rotator and fault gate")
class Rotation(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cb-rotation-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = self.root / "store"
        self.store.mkdir()
        self.log = self.store / "JOURNAL"
        self.lock = self.store / "VERSIONS.WRITER"
        self.head = self.store / "CBJ2.MANIFEST"
        self.next = self.store / "JOURNAL.NEXT"
        self.pax = segment_path(self.store, 1)
        self.index = sidecar_path(self.store, 1)
        self.history = [packet(63, 1, 1), packet(0, 1, 2), packet(63, 2, 3)]
        self.groups = [group(1, self.history[:2]), group(3, self.history[2:])]
        self.original = b"".join(self.groups)
        self.log.write_bytes(self.original)

    def invoke(self, program=None, fault="", status=0):
        result = subprocess.run([program or rotate], cwd=self.root, timeout=30, capture_output=True,
                                env=dict(os.environ, CB_TEST_FAULT=fault))
        self.assertEqual(result.returncode, status, result.stderr[:240])
        self.assertEqual(result.stdout, b"" if status else b"3\n")
        return result.stderr.decode()

    def read_current(self, expected=b"", status=0):
        before = fingerprints(self.store)
        result = subprocess.run([current], cwd=self.root, timeout=30, capture_output=True)
        self.assertEqual(result.returncode, status, result.stderr[:240])
        self.assertTrue(result.stdout == expected, "latest rows differ from key-ordered CBU1 records")
        self.assertEqual(fingerprints(self.store), before)

    def refuse(self):
        self.read_current(status=3)
        before = fingerprints(self.store)
        with self.assertRaisesRegex(RuntimeError, "server exited with 3$"):
            with serve(compiler, server, self.root, on_start=lambda child: child.wait(timeout=10)):
                pass
        self.assertEqual(fingerprints(self.store), before)
        self.invoke(status=1)
        self.assertEqual(fingerprints(self.store), before)

    def verify_retries(self):
        before = fingerprints(self.store)
        with serve(compiler, server, self.root) as (peer, _):
            peer.sendall(packet(0, 1) + packet(63, 2))
            self.assertEqual([receive(peer), receive(peer)], [(2, 3), (3, 3)])
        self.assertEqual(fingerprints(self.store), before)

    def test_pax_and_ancestry_bytes_retry_and_first_new_sequence(self):
        self.read_current(self.history[1] + self.history[2])
        self.invoke()
        self.read_current(self.history[1] + self.history[2])
        self.assertEqual(set(self.store.iterdir()), {self.pax, self.index, self.head, self.next})
        records = [VALUES.unpack_from(frame, HEADER.size) for frame in self.history]
        with TemporaryDirectory() as directory:
            reference = Path(directory)
            descriptor = write_segment(reference, 3, 1, records)
            self.assertTrue(self.pax.read_bytes() == segment_path(reference, 1).read_bytes())
            self.assertEqual(self.index.read_bytes(), expected_sidecar(reference, descriptor, WIDTH))
        seals = b"".join(frame[:24] + frame[-20:] for frame in self.groups)
        body = struct.pack("<7Q", 0x31524243, 1, 3, descriptor[-1], len(self.original), checksum(seals), 2)
        marker = body + word(checksum(body))
        self.assertEqual(self.head.read_bytes(), marker)
        self.assertEqual(self.next.read_bytes(), marker)
        self.verify_retries()
        with serve(compiler, server, self.root) as (peer, _):
            for bad in (packet(63, 1), packet(63, 4), flip(packet(0, 1), 300)):
                with connect(peer) as offender:
                    offender.sendall(bad)
                    self.assertEqual(drain(offender), b"")
            peer.sendall(packet(0, 2))
            self.assertEqual(receive(peer), (4, 4))
        self.read_current(packet(0, 2, 4) + self.history[2])
        fourth = group(4, [packet(0, 2, 4)])
        self.assertTrue(self.next.read_bytes() == marker + fourth)
        before = fingerprints(self.store)
        self.invoke()
        self.assertEqual(fingerprints(self.store), before)
        with serve(compiler, server, self.root) as (peer, _):
            peer.sendall(packet(0, 2) + packet(63, 2) + packet(63, 3))
            self.assertEqual([receive(peer) for _ in range(3)], [(4, 4), (3, 4), (5, 5)])
        self.assertTrue(self.next.read_bytes() == marker + fourth + group(5, [packet(63, 3, 5)]))

    def test_writer_exclusion_and_torn_source(self):
        with serve(compiler, server, self.root) as (peer, _):
            peer.sendall(packet(63, 2))
            self.assertEqual(receive(peer), (3, 3))
            before = fingerprints(self.store)
            self.read_current(status=2)
            self.invoke(status=1)
            self.assertEqual(fingerprints(self.store), before)
        for data in (self.original[:-1], flip(self.original, 245), b""):
            with self.subTest(length=len(data)):
                self.log.write_bytes(data)
                self.invoke(status=1)
                self.assertEqual(list(self.store.iterdir()), [self.log])
                self.assertTrue(self.log.read_bytes() == data)

    def test_missing_corrupt_or_unrelated_checkpoint(self):
        self.invoke()
        for path in (self.head, self.next, self.pax, self.index):
            original = path.read_bytes()
            for data in (None, original[:-1], flip(original, len(original)//2)):
                with self.subTest(file=path.name, size=len(data) if data else None):
                    if data is None:
                        path.unlink()
                    else:
                        path.write_bytes(data)
                    self.refuse()
                    path.write_bytes(original)
        # Recomputed metadata checksums alone must not make a wrong LSN valid.
        original = self.head.read_bytes()
        for path in (self.next, self.head):
            path.write_bytes(replace_word(original, 2, 4))
        self.refuse()
        for path in (self.next, self.head):
            path.write_bytes(original)
        # A same-size, independently valid old log with a different value.
        other = group(1, [flip(self.history[0], 250), self.history[1]]) + self.groups[1]
        self.assertEqual(len(other), len(self.original))
        self.log.write_bytes(other)
        self.refuse()

    def test_replay_rejects_torn_stale_or_skipped_suffix(self):
        self.invoke()
        header = self.next.read_bytes()
        valid = group(4, [packet(0, 2, 4)])
        for label, suffix in (("torn", valid[:-1]), ("corrupt", flip(valid, 250)),
                              ("gap", group(5, [packet(0, 2, 5)])), ("overlap", self.groups[-1]),
                              ("version", group(4, [packet(0, 3, 4)]))):
            with self.subTest(label=label):
                self.next.write_bytes(header + suffix)
                self.refuse()

    def test_reclaim_preserves_acknowledged_successor(self):
        self.invoke()
        # Simulate the published state before either unlink. The old file
        # can survive while the restarted writer appends a genuine suffix.
        self.log.write_bytes(self.original)
        intent = self.store / "CBJ2.ROTATING"
        intent.touch()
        with serve(compiler, server, self.root) as (peer, _):
            peer.sendall(packet(0, 2))
            self.assertEqual(receive(peer), (4, 4))
        manifest = self.head.read_bytes()
        tail = manifest + group(4, [packet(0, 2, 4)])
        self.assertTrue(self.next.read_bytes() == tail)
        # A missing manifest must not turn a live tail into disposable
        # preparation scratch, even with both intent and parent present.
        self.head.unlink()
        self.refuse()
        self.head.write_bytes(manifest)
        self.invoke()
        self.assertFalse(self.log.exists())
        self.assertFalse(intent.exists())
        self.assertTrue(self.next.read_bytes() == tail)
        self.read_current(packet(0, 2, 4) + self.history[2])
        with serve(compiler, server, self.root) as (peer, _):
            peer.sendall(packet(0, 2))
            self.assertEqual(receive(peer), (4, 4))
        self.assertTrue(self.next.read_bytes() == tail)

    def test_recover_each_interrupted_rotation(self):
        # Obtain the real trace, then verify every fault reached its intended
        # operation. A crash leaves a stale lock until the child is reaped.
        trace = self.invoke(gate)
        self.assertEqual(trace, "FD" + "W" * 751 + "FWFDWFWFDRDDUXD")
        expected = fingerprints(self.store)
        # One segment header followed by 750 two-column blocks. Inject at
        # the header, first, middle and last payload block, then exercise
        # every other operation. Still compare the unsampled trace in full.
        first = trace.index("W" * 751) + 2
        selected = [(i, op) for i, op in enumerate(trace, 1)
                    if not first < i < first + 749 or i == first + 375]
        cases = 0
        for index, event in selected:
            for action in ("BEATS" if event == "W" else "BEA"):
                fault = f"{action}{index}"
                with self.subTest(fault=fault, event=event):
                    for path in self.store.iterdir():
                        path.unlink()
                    self.log.write_bytes(self.original)
                    status = {"S": 0, "E": 1}.get(action, -signal.SIGKILL)
                    observed = self.invoke(gate, fault, status)
                    target = trace[:index] + "W" + trace[index:] if action == "S" else trace[:index]
                    # The PAX builder still attempts sync and close after
                    # a failed segment/index write, then propagates EIO.
                    if action == "E" and event == "W":
                        self.assertIn(observed, (target, target + "F"))
                    else:
                        self.assertEqual(observed, target)
                    if status < 0:
                        self.assertTrue(self.lock.exists())
                        self.lock.unlink()
                    if self.log.exists():
                        self.assertTrue(self.log.read_bytes() == self.original)
                    else:
                        # The unlink of the rotation intent can itself fail.
                        published = fingerprints(self.store)
                        if "CBJ2.ROTATING" in published:
                            self.assertEqual(published.pop("CBJ2.ROTATING"), hashlib.sha256(b"").digest())
                        self.assertEqual(published, expected)
                    self.invoke()
                    self.assertEqual(fingerprints(self.store), expected)
                    self.verify_retries()
                    cases += 1
        events = "".join(op for _, op in selected)
        print(f"rotation events={events} cases={cases}")


if __name__ == "__main__":
    from resident import serve
    from test_hybrid_server import drain
    from test_journal import flip
    from test_journal64 import group
    from test_row import checksum, replace_word, word
    from test_row_server import receive
    from test_selective import expected_sidecar, sidecar_path
    from test_store import segment_path, write_segment
    from test_updates import HEADER, VALUES, WIDTH, connect, packet
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("compiler", "server", "rotate", "gate", "current"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    compiler, server, rotate, gate, current = (
        path.resolve() for path in (args.compiler, args.server, args.rotate, args.gate, args.current)
    )
    native_main(argv=[__file__])
