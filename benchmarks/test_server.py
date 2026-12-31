# SPDX-License-Identifier: Apache-2.0
"""Exercise the pinned Column server through the official loopback launcher."""

import argparse
from contextlib import contextmanager
from pathlib import Path
import re
import select
import socket
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

if __package__:
    from .test_indexed_loader import indexed
    from .test_selective import sidecar_path
    from .test_store import expected, segment_path
else:
    from test_indexed_loader import indexed
    from test_selective import sidecar_path
    from test_store import expected, segment_path

ROOT = Path(__file__).resolve().parents[1]
LOCAL = "127.0.0.1"
REQUEST = struct.Struct("<H")
REPLY = struct.Struct("<6Q")


@contextmanager
def running(compiler, root):
    """Grant only the test directory and a four-connection IPv4 loopback listener."""
    command = [sys.executable, Path(compiler).resolve() / "crank-stream",
               "--listen", f"{LOCAL}:0", "--accept-from", "127.0.0.0/8",
               "--max-connections", "4", "--clock", "--files", Path(root).resolve(),
               ROOT / "engine/column/server.crk"]
    with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                          stderr=subprocess.PIPE) as launcher:
        try:
            if not select.select([launcher.stderr], [], [], 180)[0]:
                raise TimeoutError("no loopback grant received from crank-stream")
            line = launcher.stderr.readline()
            match = re.fullmatch(rb"crank-stream: listening on 127\.0\.0\.1:(\d+)\n", line)
            if not match:
                raise RuntimeError(f"server launch failed: {line!r}")
            yield int(match[1])
        finally:
            # SIGTERM lets crank-stream stop and reap the native server.
            if launcher.poll() is None:
                launcher.terminate()
            _, errors = launcher.communicate(timeout=30)
        if launcher.returncode:
            raise RuntimeError(f"server exit {launcher.returncode}: {errors[:500]!r}")


def connect(port):
    return socket.create_connection((LOCAL, port), timeout=10)


def receive(peer):
    data = bytearray()
    while len(data) < REPLY.size:
        part = peer.recv(REPLY.size - len(data))
        if not part:
            raise EOFError(f"incomplete response after {len(data)} bytes")
        data.extend(part)
    return REPLY.unpack(data)


@unittest.skipUnless(__name__ == "__main__", "needs crank-stream, native loader and selective reader")
class ColumnServer(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cb-column-server-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = self.root / "store"
        self.store.mkdir()
        self.batches = []
        self.append([(i, i * 7, 8192 - i) for i in range(257)])
        self.append([(255, 17, 47), (256, 19, 53)])

    def append(self, rows):
        self.batches.append(rows)
        generation = len(self.batches)
        run = subprocess.run([loader], cwd=self.store, input=indexed(generation, rows),
                             capture_output=True, check=True, timeout=30)
        self.assertEqual(run.stdout, f"{generation}\n".encode())

    def fresh(self, column):
        run = subprocess.run([selective], cwd=self.store, input=REQUEST.pack(column),
                             capture_output=True, check=True, timeout=30)
        self.assertEqual(run.stdout, expected(self.batches, column))
        return tuple(map(int, run.stdout.splitlines()))

    def test_fragment_pipeline_peer_isolation_and_pinned_snapshot(self):
        answers = [self.fresh(i) for i in range(3)]
        with running(compiler, self.root) as port, connect(port) as slow, connect(port) as fast:
            # This peer cannot finish a request until a different one has progressed.
            slow.sendall(REQUEST.pack(2)[:1])
            columns = [0, 2, 1, 0, 1]
            fast.sendall(b"".join(REQUEST.pack(c) for c in columns))
            for column in columns:
                self.assertEqual(receive(fast), answers[column])
            self.assertFalse(select.select([slow], [], [], 0)[0])
            slow.sendall(REQUEST.pack(2)[1:])
            self.assertEqual(receive(slow), answers[2])

            with connect(port) as invalid:
                invalid.sendall(REQUEST.pack(3))
                self.assertEqual(invalid.recv(1), b"")
            self.append([(0, 33, 99)])
            self.assertNotEqual(self.fresh(2), answers[2])
            # Pinning includes the original CRCs. A new process needs the index again.
            sidecar_path(self.store, 1).unlink()
            check = subprocess.run([selective], cwd=self.store, input=REQUEST.pack(2),
                                   capture_output=True, timeout=30)
            self.assertEqual((check.returncode, check.stdout), (1, b""), check.stderr)
            # Both existing and newly connected peers use the server's original generation.
            with connect(port) as late:
                for peer in (fast, late):
                    peer.sendall(REQUEST.pack(2))
                    self.assertEqual(receive(peer), answers[2])

    def test_damaged_projection_drops_only_affected_peer(self):
        answer = self.fresh(1)
        with running(compiler, self.root) as port, connect(port) as good, connect(port) as bad:
            good.sendall(REQUEST.pack(1))
            self.assertEqual(receive(good), answer)
            # Inject a fault in a live cell of column two after the snapshot is pinned.
            with segment_path(self.store, 2).open("r+b") as segment:
                segment.seek(80 + 2 * 2048)
                segment.write(b"\xff")
            bad.sendall(REQUEST.pack(2))
            self.assertEqual(bad.recv(1), b"")
            good.sendall(REQUEST.pack(1))
            self.assertEqual(receive(good), answer)
            self.assertEqual(self.fresh(1), answer)


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("compiler", "loader", "selective"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    compiler, loader, selective = (p.resolve() for p in (args.compiler, args.loader, args.selective))
    native_main(argv=[__file__])
