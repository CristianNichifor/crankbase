# SPDX-License-Identifier: Apache-2.0
"""Exercise the bounded read-only CBT1 server against independent Hybrid stores."""

import argparse
from pathlib import Path
import socket
import struct
from tempfile import TemporaryDirectory
import unittest


REPLY = struct.Struct("<5Q")


def request(tenant, column=0):
    return struct.pack("<4sHH", b"CBT1", tenant, column)


def receive(peer):
    data = bytearray()
    while len(data) < REPLY.size:
        part = peer.recv(REPLY.size - len(data))
        if not part:
            raise EOFError(f"incomplete tenant reply after {len(data)} bytes")
        data.extend(part)
    return REPLY.unpack(data)


@unittest.skipUnless(__name__ == "__main__", "needs native tenant server")
class Tenants(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cb-tenants-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        for tenant in (1, 2, 1024):
            self.write(tenant, fixture(tenant)[0])

    def write(self, tenant, files):
        store = self.root / str(tenant)
        store.mkdir(exist_ok=True)
        for name, data in files.items():
            (store / name).write_bytes(data)

    def verify(self, peer, tenant, column, visited):
        self.assertEqual(receive(peer), (tenant, column, (tenant << 32) + column, visited, 64 * visited))

    def reject(self, first, frame):
        with socket.create_connection(first.getpeername(), timeout=10) as other:
            other.sendall(frame)
            self.assertEqual(drain(other), b"")

    def test_fragment_pipeline_and_shared_visit_count(self):
        before = {path.name: snapshot(path) for path in self.root.iterdir()}
        with serve(compiler, tenants, self.root) as (first, _):
            with socket.create_connection(first.getpeername(), timeout=10) as second:
                frame = request(1024, 1499)
                first.sendall(frame[:5])
                second.sendall(request(1, 0) + request(2, 1499))
                self.verify(second, 1, 0, 1)
                self.verify(second, 2, 1499, 2)
                first.sendall(frame[5:] + request(1, 1499) + request(1024, 0))
                self.verify(first, 1024, 1499, 3)
                second.sendall(request(1024, 831))
                self.verify(second, 1024, 831, 3)
                self.verify(first, 1, 1499, 3)
                self.verify(first, 1024, 0, 3)
        self.assertEqual({path.name: snapshot(path) for path in self.root.iterdir()}, before)

    def test_invalid_or_incomplete_requests_do_not_pin_stores(self):
        with serve(compiler, tenants, self.root) as (first, _):
            for frame in (b"BAD!" + request(1)[4:], request(0), request(1025), request(65535),
                          request(2, 1500), request(1, 65535), request(3)):
                with self.subTest(frame=frame):
                    self.reject(first, frame)
            with socket.create_connection(first.getpeername(), timeout=10) as partial:
                partial.sendall(request(2)[:-1])
                partial.shutdown(socket.SHUT_WR)
                self.assertEqual(drain(partial), b"")
            first.sendall(request(1024, 0))
            self.verify(first, 1024, 0, 1)
        self.assertFalse((self.root / "3").exists())

    def test_swapped_stores_and_corrupt_files_never_return_rows(self):
        files, _ = fixture(2)
        with serve(compiler, tenants, self.root) as (first, _):
            self.write(2, fixture(1)[0])
            self.reject(first, request(2, 1499))
            self.write(2, files)
            for name, data in files.items():
                with self.subTest(name=name):
                    path = self.root / "2" / name
                    path.unlink()
                    self.reject(first, request(2))
                    path.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
                    self.reject(first, request(2))
                    path.write_bytes(data)
            # A valid checksum on a checkpoint whose columns differ from the
            # committed WAL must not allow even an unaffected column through.
            row = tuple((2 << 32) + column for column in range(1500))
            self.write(2, {"HYBRID.CHECKPOINT": image(files["HYBRID.MANIFEST"], [row[:-1] + (42,)])})
            self.reject(first, request(2))
            self.write(2, files)
            first.sendall(request(1, 9) + request(2, 1499))
            self.verify(first, 1, 9, 1)
            self.verify(first, 2, 1499, 2)

    def test_valid_hybrid_stores_outside_the_single_row_profile(self):
        row = tuple((2 << 32) + column for column in range(1500))
        with serve(compiler, tenants, self.root) as (first, _):
            for rows in ([row[:-1]], [row, row]):
                packet = batch(1, rows)
                head = manifest(packet, len(rows[0]), len(rows), 1)
                self.write(2, {"HYBRID.WAL": packet, "HYBRID.MANIFEST": head,
                               "HYBRID.CHECKPOINT": image(head, rows)})
                self.reject(first, request(2))
            self.write(2, fixture(2)[0])
            first.sendall(request(2, 0))
            self.verify(first, 2, 0, 1)

    def test_manifest_stays_pinned_until_restart(self):
        with serve(compiler, tenants, self.root) as (first, _):
            first.sendall(request(2, 1499))
            self.verify(first, 2, 1499, 1)
            with (self.root / "2" / "HYBRID.WAL").open("ab") as wal:
                wal.write(b"partial unpublished frame")
            first.sendall(request(2, 0))
            self.verify(first, 2, 0, 1)
            row = tuple((2 << 32) + column for column in range(1499)) + (42,)
            packet = batch(1, [row])
            head = manifest(packet, 1500, 1, 1)
            self.write(2, {"HYBRID.WAL": packet, "HYBRID.MANIFEST": head,
                           "HYBRID.CHECKPOINT": image(head, [row])})
            self.reject(first, request(2, 1499))
            first.sendall(request(1, 9))
            self.verify(first, 1, 9, 2)
        with serve(compiler, tenants, self.root) as (first, _):
            first.sendall(request(2, 1499))
            self.assertEqual(receive(first), (2, 1499, 42, 1, 64))


if __name__ == "__main__":
    from resident import serve
    from tenant_cost import fixture
    from test_checkpoint import image
    from test_hybrid import batch, manifest, snapshot
    from test_hybrid_server import drain
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("tenants", type=Path)
    args = parser.parse_args()
    compiler, tenants = args.compiler.resolve(), args.tenants.resolve()
    native_main(argv=[__file__])
