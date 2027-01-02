# SPDX-License-Identifier: Apache-2.0
"""Check exact anchored prefixes and retry decisions across native process deaths."""

import argparse
import os
from pathlib import Path
import signal
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

if __package__:
    from .word_oracle import xxh64
else:
    from word_oracle import xxh64


WAL = "ANCHORED.WAL"
HEAD = "ANCHORED.HEAD"
HISTORY = ((17, 1, 7), (29, 1, 9), (61, 1, 7), (17, 2, 9))
UPDATE = "UPDATE data SET c2=9 WHERE c0=17 AND c1=1"
# WAL write/sync, HEAD write/sync, publish, two directory syncs, reply.
ORDER = "WSHMPDFR"


def sealed(data):
    return data + struct.pack("<Q", xxh64(data))


def image(identity, history):
    wal = bytearray(struct.pack("<8sQQ", b"CBIW0001", identity, 1))
    digest = xxh64(wal)
    for lsn, mutation in enumerate(history, 1):
        record = sealed(struct.pack("<4Q", lsn, *mutation))
        digest = xxh64(struct.pack("<Q", digest) + record)
        wal += record
    head = sealed(struct.pack("<8s5Q", b"CBIH0001", identity, 1, len(history), len(wal), digest))
    return {WAL: bytes(wal), HEAD: head}


@unittest.skipUnless(__name__ == "__main__", "needs native anchored pgwire service")
class PgAnchored(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix="cb-anchored-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def seed(self, root):
        store = root / "store"
        store.mkdir(parents=True)
        subprocess.run([initializer], cwd=root, check=True, timeout=10)
        identity, = struct.unpack_from("<Q", (store / WAL).read_bytes(), 8)
        self.assertNotEqual(identity, 0)
        self.check_files(store, identity, 0)
        with serve(compiler, server, root) as (peer, _):
            startup(peer)
            for high, (key, _, group) in enumerate(HISTORY[:3], 1):
                one(peer, insert(key, group), None, None, "INSERT 0 1")
                self.check_files(store, identity, high)
        return identity

    def check_files(self, store, identity, high):
        for name, expected in image(identity, HISTORY[:high]).items():
            self.assertEqual((store / name).read_bytes(), expected, name)

    def check_prefix(self, peer, root, identity, high):
        self.check_files(root / "store", identity, high)
        one(peer, "SELECT crank_lsn()", "crank_lsn", [str(high)], "SELECT 1")
        winners = {key: (version, group) for key, version, group in HISTORY[:high]}
        for key, pair in winners.items():
            for column, value in enumerate(pair, 1):
                sql = f"SELECT c{column} FROM data WHERE c0={key} AT LEAST LSN {high}"
                one(peer, sql, f"c{column}", [str(value)], "SELECT 1")
        for expression, function in (("COUNT(*)", "count"), ("SUM(c0)", "sum"), ("AVG(c0)", "avg")):
            sql = f"SELECT c2, {expression} FROM data GROUP BY c2 AT LEAST LSN {high}"
            expected = grouped({key: value for key, (_, value) in winners.items()}, function)
            self.assertEqual(rows(query(peer, sql))[1:], (expected, [f"SELECT {len(expected)}"]))

    def error(self, peer, sql, code):
        messages = query(peer, sql)
        self.assertEqual([tag for tag, _ in messages], [b"E", b"Z"])
        self.assertEqual(decode_error(messages[0][1])["C"], code)

    def inject(self, root, fault, *, repair=False):
        operation, action = fault
        status = 3 if action in "ET" else -signal.SIGKILL
        trace = root / "trace"
        children = []
        response = bytearray()
        options = {"CB_ANCHORED_FAULT": fault}
        if repair:
            options["CB_ANCHORED_REPAIR"] = "1"
        with patch.dict(os.environ, options), trace.open("wb") as sink:
            with self.assertRaisesRegex(RuntimeError, f"^server exited with {status}$"):
                with serve(compiler, server.with_name("gate"), root,
                           stderr=sink, on_start=children.append) as (peer, _):
                    if not repair:
                        startup(peer)
                        peer.sendall(packet(b"Q", UPDATE.encode() + b"\0"))
                    while chunk := peer.recv(256):
                        response.extend(chunk)
                    children[0].wait(timeout=10)
        suffix = {"A": "+", "T": "/"}.get(action, "")
        order = "HMPDF" if repair else ORDER
        self.assertEqual(trace.read_bytes(), (order[:order.index(operation) + 1] + suffix).encode())
        ack = packet(b"C", b"UPDATE 1\0") + packet(b"Z", b"I")
        self.assertEqual(response, ack if fault == "RA" else b"")
        # Only after serve has reaped the sole writer in this private fixture.
        (root / "store/VERSIONS.WRITER").unlink(missing_ok=True)

    def test_commit_faults_and_exact_retries(self):
        for operation in ORDER:
            actions = "BA" if operation == "R" else "BAE"
            if operation in "WH":
                actions += "T"
            for action in actions:
                fault = operation + action
                with self.subTest(fault=fault):
                    root = self.root / fault
                    identity = self.seed(root)
                    self.inject(root, fault)
                    # SIGKILL preserves a completed rename even before directory sync.
                    high = 4 if operation in "DFR" or fault == "PA" else 3
                    for expected in (high, 4):
                        with serve(compiler, server, root) as (peer, _):
                            startup(peer)
                            self.check_prefix(peer, root, identity, expected)
                            for _ in range(2):
                                one(peer, UPDATE, None, None, "UPDATE 1")
                            self.error(peer, UPDATE.replace("c2=9", "c2=4"), "40001")
                            self.error(peer, insert(1000000, 3), "42501")
                            self.check_prefix(peer, root, identity, 4)

    def test_interrupted_repair_preserves_committed_prefix(self):
        for fault in ("HT", "ME", "PB", "PA", "DE", "FE"):
            with self.subTest(fault=fault):
                root = self.root / fault
                identity = self.seed(root)
                # Full valid record without HEAD publication, as after a WAL sync.
                (root / "store" / WAL).write_bytes(image(identity, HISTORY)[WAL])
                self.inject(root, fault, repair=True)
                for high in (3, 4):
                    with serve(compiler, server, root) as (peer, _):
                        startup(peer)
                        self.check_prefix(peer, root, identity, high)
                        one(peer, UPDATE, None, None, "UPDATE 1")
                        self.check_prefix(peer, root, identity, 4)

    def test_invalid_committed_versions_refuse_repair(self):
        identity = self.seed(self.root)
        for mutation in ((17, 1, 9), (17, 3, 9), (81, 2, 9), (1000000, 1, 9)):
            with self.subTest(mutation=mutation):
                # Correct checksums, invalid history. Even an uncommitted suffix
                # must remain intact until the entire committed replay succeeds.
                files = image(identity, (*HISTORY[:3], mutation))
                files[WAL] += b"tail"
                for name, data in files.items():
                    (self.root / "store" / name).write_bytes(data)
                self.refuse(self.root)

    def refuse(self, root):
        store = root / "store"

        def contents():
            return {path.name: path.read_bytes() for path in store.iterdir()}

        before = contents()
        with self.assertRaisesRegex(RuntimeError, "^server exited with 3$"):
            with serve(compiler, server, root) as (peer, _):
                self.assertEqual(peer.recv(1), b"")
        self.assertEqual(contents(), before)

    def test_live_writer_cannot_recreate_missing_files(self):
        for missing in (WAL, HEAD):
            with self.subTest(missing=missing):
                root = self.root / missing
                identity = self.seed(root)
                store = root / "store"
                children = []
                reply = None
                with self.assertRaisesRegex(RuntimeError, "^server exited with 3$"):
                    with serve(compiler, server, root, on_start=children.append) as (peer, _):
                        startup(peer)
                        (store / missing).unlink()
                        peer.sendall(packet(b"Q", UPDATE.encode() + b"\0"))
                        reply = peer.recv(1)
                        children[0].wait(timeout=10)
                self.assertEqual(reply, b"")
                expected = image(identity, HISTORY[:3])
                del expected[missing]
                self.assertEqual({p.name: p.read_bytes() for p in store.iterdir()}, expected)

    def test_explicit_initialization_only(self):
        root = self.root / "missing"
        (root / "store").mkdir(parents=True)
        self.refuse(root)
        identity = self.seed(self.root)
        for missing in (None, HEAD, WAL):
            with self.subTest(missing=missing):
                files = image(identity, HISTORY[:3])
                files.pop(missing, None)
                for name in (HEAD, WAL):
                    path = self.root / "store" / name
                    if name in files:
                        path.write_bytes(files[name])
                    else:
                        path.unlink()
                result = subprocess.run([initializer], cwd=self.root, timeout=10)
                self.assertEqual(result.returncode, 3)
                self.assertEqual({p.name: p.read_bytes() for p in (self.root / "store").iterdir()}, files)

    def test_missing_truncated_swapped_and_inconsistent_files(self):
        identity = self.seed(self.root)
        other = self.seed(self.root / "other")
        self.assertNotEqual(identity, other)
        good = image(identity, HISTORY[:3])
        foreign = image(other, HISTORY[:3])
        wal, head = good[WAL], good[HEAD]
        changed = image(identity, ((17, 1, 8), *HISTORY[1:3]))
        for name, cases in (
            (WAL, (None, b"", wal[:-1], wal[:-40], wal[:24], foreign[WAL],
                   wal + bytes(41), changed[WAL], wal[:-1] + bytes([wal[-1] ^ 1]))),
            (HEAD, (None, b"", head[:-1], head + b"x", foreign[HEAD], changed[HEAD],
                    head[:-1] + bytes([head[-1] ^ 1]))),
        ):
            for index, replacement in enumerate(cases):
                with self.subTest(name=name, case=index):
                    path = self.root / "store" / name
                    if replacement is None:
                        path.unlink()
                    else:
                        path.write_bytes(replacement)
                    self.refuse(self.root)
                    path.write_bytes(good[name])
        # Preserve the outer checksum while breaking individual HEAD fields.
        for offset in range(0, 48, 8):
            with self.subTest(field=offset):
                body = bytearray(head[:48])
                body[offset] ^= 2
                (self.root / "store" / HEAD).write_bytes(sealed(bytes(body)))
                self.refuse(self.root)


if __name__ == "__main__":
    from resident import serve
    from test_pg_current import decode_error, one, packet, query, rows, startup
    from test_pg_indexed import grouped, insert
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("generations", type=Path)
    args = parser.parse_args()
    compiler = args.compiler.resolve()
    server = args.generations.resolve() / "pg_anchored" / "program"
    initializer = args.generations.resolve() / "init_anchored" / "program"
    native_main(argv=[__file__])
