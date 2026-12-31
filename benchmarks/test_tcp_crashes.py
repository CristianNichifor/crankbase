# SPDX-License-Identifier: Apache-2.0
"""Fault a second TCP insert or update after the first durable reply."""

import argparse
import os
from pathlib import Path
import signal
import socket
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

if __package__:
    from .test_row import checksum, expected_output, frame
else:
    from test_row import checksum, expected_output, frame

FIRST = b"DFDWFRDDWFWFRDD"
SECOND = b"WFWFRDD"
ROWS = [(9, 41, False), (3, 83, False)]


def receive(peer):
    reply = bytearray()
    while len(reply) < 16:
        part = peer.recv(16 - len(reply))
        if not part:
            break
        reply.extend(part)
    return bytes(reply)


def wide_payload(key, value):
    return struct.pack("<QQ", key, value) * 750


def update(version, sequence=0):
    # Both versions target key 1. The server assigns the sequence on commit.
    return struct.pack("<4sHHIQ", b"CBU1", 1500, 0, 1, sequence) + wide_payload(1, version)


def requests(profile, prior):
    for sequence, (key, value, _) in enumerate(ROWS, 1):
        if profile == "VERSIONS":
            # Only the current version is eligible for an exact retry.
            if sequence >= prior:
                yield sequence, update(sequence)
        elif profile == "HYBRID":
            header = struct.pack("<4sHHIQ", b"CBA1", 1500, 0, 1, 0)
            yield sequence, header + wide_payload(key, value)
        else:
            yield sequence, struct.pack("<QQQ", 0x31524243, key, value)


@unittest.skipUnless(__name__ == "__main__", "needs wrapped Row and Hybrid servers and native readers")
class TCPRecovery(unittest.TestCase):
    def exchange(self, root, fault="", prior=0):
        family, address, _ = _listen.local_endpoint("127.0.0.1:0")
        ranges = _listen.peer_ranges(["127.0.0.0/8"], address)
        with _listen.bound_listener(family, address, 0, 1) as listener:
            port = listener.getsockname()[1]
            grant = _listen.grant_text(listener.fileno(), 1, address, port, ranges, 1)
            with socket.create_connection(("127.0.0.1", port), timeout=10) as peer:
                with patch.dict(os.environ, CB_TEST_FAULT=fault):
                    child = _listen.start(self.server, [], root, listener, grant, _listen.SERVER_VARIABLE,
                                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                listener.close()
                with child:
                    try:
                        # Wait for the first reply before sending the second request.
                        # This forces distinct publication groups even on a busy runner.
                        for sequence, request in requests(self.profile, prior):
                            peer.sendall(request)
                            if sequence == 2 and fault and not fault.startswith("S"):
                                self.assertEqual(receive(peer), b"", "acknowledged an uncertain write")
                            else:
                                expected = struct.pack("<QQ", sequence, max(sequence, prior))
                                self.assertEqual(receive(peer), expected)
                        shutdown = not fault or fault.startswith("S")
                        if shutdown:
                            child.terminate()
                        stdout, events = child.communicate(timeout=10)
                        if shutdown:
                            # The Linux SIGTERM handler writes once to its eventfd.
                            # Keep this wakeup out of the publication fault sweep.
                            self.assertTrue(events.endswith(b"W"), events)
                            events = events[:-1]
                        self.assertEqual(stdout, b"")
                        self.assertEqual(peer.recv(1), b"")
                    finally:
                        if child.poll() is None:
                            child.kill()
                return child.returncode, events

    def replay(self, folder, count):
        if self.profile == "VERSIONS":
            # An interrupted append may leave an uncommitted suffix.
            prefix = b"".join(update(i, i) for i in range(1, count + 1))
            self.assertEqual((folder / "VERSIONS.WAL").read_bytes()[:len(prefix)], prefix)
            head = struct.pack("<7Q", 0x314D5643, 1, len(prefix), 1500, count, 64, checksum(prefix))
            self.assertEqual((folder / "VERSIONS.MANIFEST").read_bytes(),
                             head + struct.pack("<Q", checksum(head)))
            result = subprocess.run([self.reader], cwd=folder, capture_output=True, timeout=10, check=True)
            self.assertEqual(result.stdout, update(count, count))
            return
        if self.profile == "HYBRID":
            payload = b"".join(wide_payload(k, v) for k, v, _ in ROWS[:count])
            result = subprocess.run([self.reader], cwd=folder, capture_output=True, timeout=10, check=True)
            self.assertEqual(result.stdout, payload)
            return
        batches = [[row] for row in ROWS[:count]]
        for key, _, _ in ROWS:
            result = subprocess.run([self.reader], cwd=folder, input=struct.pack("<QQ", key, count),
                                    capture_output=True, timeout=10, check=True)
            self.assertEqual(result.stdout, expected_output(batches, key, count))

    def inject(self, root, index, mode):
        folder = root / "store"
        folder.mkdir()
        status, events = self.exchange(root, f"{mode}{len(FIRST) + index + 1}")
        if mode == "S":
            self.assertEqual(status, 0)
            self.assertEqual(events, FIRST + SECOND[:index] + b"W" + SECOND[index:])
        else:
            if mode == "E":
                self.assertEqual(status, 3)
            else:
                self.assertEqual(status, -signal.SIGKILL)
            self.assertEqual(events, FIRST + SECOND[:index + 1])

        # The child has been reaped. Only the test owns this disposable store.
        (folder / f"{self.profile}.WRITER").unlink(missing_ok=True)
        rename = SECOND.index(b"R")
        published = mode == "S" or index > rename or (index == rename and mode == "A")
        visible = 2 if published else 1
        self.replay(folder, visible)
        # Reopen and require only a missing write to publish on retry.
        self.assertEqual(self.exchange(root, prior=visible), (0, b"D" if published else b"D" + SECOND))
        self.replay(folder, 2)
        if self.profile == "VERSIONS":
            expected = update(1, 1) + update(2, 2)
        elif self.profile == "HYBRID":
            expected = b"".join(struct.pack("<4sHHIQ", b"CBH1", 1500, 0, 1, i) + wide_payload(k, v)
                                for i, (k, v, _) in enumerate(ROWS, 1))
        else:
            expected = b"".join(frame(i, i, [row]) for i, row in enumerate(ROWS, 1))
        self.assertEqual((folder / f"{self.profile}.WAL").read_bytes(), expected)

    def sweep(self, label):
        with TemporaryDirectory(prefix="cb-tcp-trace-") as directory:
            root = Path(directory)
            (root / "store").mkdir()
            self.assertEqual(self.exchange(root), (0, FIRST + SECOND))
            self.replay(root / "store", 2)

        cases = 0
        for index, event in enumerate(SECOND):
            for mode in ("BAEST" if event == ord("W") else "BAE"):
                with self.subTest(call=index + 1, event=chr(event), mode=mode):
                    with TemporaryDirectory(prefix="cb-tcp-fault-") as directory:
                        self.inject(Path(directory), index, mode)
                    cases += 1
        print(f"{label} first_events={FIRST.decode()} second_events={SECOND.decode()} cases={cases}")

    def test_second_insert_faults(self):
        for profile, label, server, reader in (
            ("ROW", "tcp", args.wrapped_server, args.rowreader),
            ("HYBRID", "hybrid-tcp", args.wrapped_hybridserver, args.hotreader),
            ("VERSIONS", "updates-tcp", args.wrapped_updates, args.current),
        ):
            with self.subTest(profile=profile):
                self.profile = profile
                self.server = server.resolve()
                self.reader = reader.resolve()
                self.sweep(label)


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("wrapped_server", type=Path)
    parser.add_argument("rowreader", type=Path)
    parser.add_argument("wrapped_hybridserver", type=Path)
    parser.add_argument("hotreader", type=Path)
    parser.add_argument("wrapped_updates", type=Path)
    parser.add_argument("current", type=Path)
    args = parser.parse_args()
    sys.path.insert(0, str(args.compiler.resolve()))
    from tools.connected_stream import _listen
    sys.path.pop(0)
    native_main(argv=[__file__])
