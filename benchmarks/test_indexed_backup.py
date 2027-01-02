# SPDX-License-Identifier: Apache-2.0
"""Offline backup and named-LSN restore against an independent anchored image."""

import argparse
import os
from pathlib import Path
import shutil
import signal
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest


WAL = "ANCHORED.WAL"
HEAD = "ANCHORED.HEAD"
LOCK = "VERSIONS.WRITER"
STAGE = "ANCHORED.STAGE"
TARGET = "RESTORE.LSN"
MOVE = "UPDATE data SET c2=9 WHERE c0=17 AND c1=1"
HISTORY = ((17, 1, 7), (29, 1, 9), (61, 1, 7), (17, 2, 9), (17, 3, 5), (101, 1, 4))
IDENTITY = 0x1234567890ABCDEF


def image(history=HISTORY, identity=IDENTITY):
    wal = bytearray(struct.pack("<8sQQ", b"CBIW0001", identity, 1))
    digest = xxh64(wal)
    for lsn, mutation in enumerate(history, 1):
        body = struct.pack("<4Q", lsn, *mutation)
        record = body + struct.pack("<Q", xxh64(body))
        digest = xxh64(struct.pack("<Q", digest) + record)
        wal.extend(record)
    head = struct.pack("<8s5Q", b"CBIH0001", identity, 1, len(history), len(wal), digest)
    return {WAL: bytes(wal), HEAD: head + struct.pack("<Q", xxh64(head))}


def write_files(folder, files):
    folder.mkdir(parents=True)
    for name, data in files.items():
        (folder / name).write_bytes(data)


def contents(folder):
    return {p.name: p.read_bytes() for p in folder.iterdir()}


def paths(root, operation):
    store, snapshot = root / "store", root / "backup"
    return (store, snapshot) if operation == backup else (snapshot, store)


@unittest.skipUnless(__name__ == "__main__", "needs native anchored backup and restore")
class IndexedBackup(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix="cb-indexed-backup-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def invoke(self, root, operation, *, success=True, fault=None):
        source, destination = paths(root, operation)
        before = contents(source)
        original = contents(destination) if destination.exists() else None
        options = {}
        executable = operation
        if fault:
            options["CB_BACKUP_FAULT"] = fault
            executable = operation.with_name("gate")
        result = subprocess.run([executable], cwd=root, env=dict(os.environ, **options),
                                capture_output=True, timeout=30)
        # SIGKILL bypasses deferred lock release. No durable source bytes
        # may change, and the next operator must still see the stale marker.
        if result.returncode == -signal.SIGKILL:
            before[LOCK] = b""
        self.assertEqual(contents(source), before)
        self.assertEqual(result.stdout, b"")
        if fault:
            # File barriers, stage directory barriers, rename and parent sync.
            order = "WSSHSSSPD"
            trace = order[:order.index(fault[0]) + 1] + ("+" if fault[1] == "A" else "")
            self.assertEqual(result.stderr, trace.encode())
            if fault[1] == "E":
                self.assertGreater(result.returncode, 0)
            else:
                self.assertEqual(result.returncode, -signal.SIGKILL)
        elif success:
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse((root / STAGE).exists())
        else:
            self.assertGreater(result.returncode, 0, result.stderr)
            self.assertEqual(contents(destination) if destination.exists() else None, original)

    def error(self, peer, sql, code):
        messages = query(peer, sql)
        self.assertEqual([tag for tag, _ in messages], [b"E", b"Z"])
        self.assertEqual(decode_error(messages[0][1])["C"], code)

    def test_grouped_history_cannot_be_split_or_downgraded(self):
        live = self.root / "grouped"
        store = live / "store"
        store.mkdir(parents=True)
        subprocess.run([initializer], cwd=live, timeout=10, check=True)
        with serve(compiler, grouped_server, live) as (peer, _):
            startup(peer)
            one(peer, "BATCH (17,0,7),(29,0,9)", "", None, "BATCH 2")
            one(peer, "SELECT crank_lsn()", "crank_lsn", ["2"], "SELECT 1")
        self.assertEqual((store / HEAD).read_bytes()[:8], b"CBIG0001")
        self.invoke(live, backup, success=False)
        self.assertFalse((live / STAGE).exists())
        # Exercise restore independently using a byte-for-byte grouped copy.
        # LSN 1 would expose half the batch. Even its endpoint is unsupported.
        drill = self.root / "drill"
        shutil.copytree(store, drill / "backup")
        for high in (1, 2):
            with self.subTest(high=high):
                (drill / TARGET).write_text(f"{high}\n")
                self.invoke(drill, restore, success=False)
                self.assertFalse((drill / STAGE).exists())

    def test_sql_backup_restore_and_retry_in_new_directory(self):
        live = self.root / "live"
        store = live / "store"
        store.mkdir(parents=True)
        subprocess.run([initializer], cwd=live, timeout=10, check=True)
        identity, = struct.unpack_from("<Q", (store / WAL).read_bytes(), 8)
        with serve(compiler, server, live) as (peer, _):
            startup(peer)
            for key, version, group in HISTORY:
                if version == 1:
                    one(peer, insert(key, group), None, None, "INSERT 0 1")
                else:
                    sql = f"UPDATE data SET c2={group} WHERE c0={key} AND c1={version - 1}"
                    one(peer, sql, None, None, "UPDATE 1")
            one(peer, "SELECT crank_lsn()", "crank_lsn", ["6"], "SELECT 1")
            self.invoke(live, backup, success=False)
        complete = image(HISTORY, identity)
        self.assertEqual(contents(store), complete)
        self.invoke(live, backup)
        self.assertEqual(contents(live / "backup"), complete)
        for high in (0, 4, 6):
            with self.subTest(high=high):
                root = self.root / str(high)
                shutil.copytree(live / "backup", root / "backup")
                (root / TARGET).write_text(f"{high}\n")
                self.invoke(root, restore)
                expected = image(HISTORY[:high], identity)
                self.assertEqual(contents(root / "store"), expected)
                for _ in range(2):
                    with serve(compiler, server, root) as (peer, _):
                        startup(peer)
                        if high == 4:
                            one(peer, MOVE, None, None, "UPDATE 1")
                            self.error(peer, MOVE.replace("c2=9", "c2=4"), "40001")
                            one(peer, "SELECT c1 FROM data WHERE c0=17", "c1", ["2"], "SELECT 1")
                            one(peer, "SELECT c2 FROM data WHERE c0=101", "c2", [], "SELECT 0")
                            self.error(peer, "SELECT c2 FROM data WHERE c0=17 AT LEAST LSN 5", "40001")
                            self.error(peer, "SELECT c2 FROM data WHERE c0=1000000", "42501")
                        if high:
                            winners = {k: g for k, _, g in HISTORY[:high]}
                            for expr, fn in (("SUM(c0)", "sum"), ("COUNT(*)", "count"), ("AVG(c0)", "avg")):
                                sql = f"SELECT c2, {expr} FROM data GROUP BY c2"
                                self.assertEqual(rows(query(peer, sql))[1], grouped(winners, fn))
                        one(peer, "SELECT crank_lsn()", "crank_lsn", [str(high)], "SELECT 1")
                    self.assertEqual(contents(root / "store"), expected)
                if high == 4:
                    # An independent branch can consume LSN 5 with different data.
                    with serve(compiler, server, root) as (peer, _):
                        startup(peer)
                        one(peer, insert(777, 8), None, None, "INSERT 0 1")
                        one(peer, "SELECT crank_lsn()", "crank_lsn", ["5"], "SELECT 1")
                    branch = image((*HISTORY[:4], (777, 1, 8)), identity)
                    self.assertEqual(contents(root / "store"), branch)
                self.assertEqual(contents(root / "backup"), complete)
                self.assertEqual(contents(store), complete)

    def fixture(self, name, operation, files=None, target=b"4"):
        root = self.root / name
        source, destination = paths(root, operation)
        write_files(source, image() if files is None else files)
        if operation == restore and target is not None:
            (root / TARGET).write_bytes(target)
        return root, destination

    def test_invalid_restore_targets(self):
        for i, target in enumerate((None, b"", b"7", b"04", b"-1", b"+4", b"4 ", b"4\n\n",
                                    b"4\x00", b"18446744073709551616", b"9" * 1024)):
            with self.subTest(target=i):
                root, _ = self.fixture(str(i), restore, target=target)
                self.invoke(root, restore, success=False)

    def test_corruption_after_target_still_blocks_restore(self):
        good = image()
        wal, head = good[WAL], good[HEAD]
        cases = ({WAL: wal}, {HEAD: head}, {**good, WAL: wal[:-40]}, {**good, WAL: wal[:-1]},
                 {**good, HEAD: head[:-1]}, {**good, HEAD: image(identity=9)[HEAD]},
                 {**good, WAL: wal[:-1] + bytes([wal[-1] ^ 1])}, {**good, WAL: wal + bytes(41)},
                 image((*HISTORY[:5], (17, 5, 6))), image((*HISTORY[:5], (1000000, 1, 5))))
        for operation in (backup, restore):
            for i, files in enumerate(cases):
                with self.subTest(operation=operation, case=i):
                    root, _ = self.fixture(f"{operation.parent.name}-{i}", operation, files)
                    self.invoke(root, operation, success=False)
                    self.assertFalse((root / STAGE).exists())

    def test_backup_copies_only_committed_bytes_and_restore_requires_exact_files(self):
        good = image()
        extra = image((*HISTORY, (17, 4, 3)))[WAL][-40:]
        for size in (1, 40):
            files = {**good, WAL: good[WAL] + extra[:size]}
            root, destination = self.fixture(f"live-{size}", backup, files)
            destination.mkdir()
            self.invoke(root, backup)
            self.assertEqual(contents(destination), good)
            root, _ = self.fixture(f"copy-{size}", restore, files)
            self.invoke(root, restore, success=False)
        root, _ = self.fixture("extra", restore, {**good, "unknown": b"data"})
        self.invoke(root, restore, success=False)

    def test_existing_destination_source_lock_and_stage_preserved(self):
        for operation in (backup, restore):
            for case in ("sentinel", "existing", "stage", "locked"):
                with self.subTest(operation=operation, case=case):
                    root, destination = self.fixture(f"{operation.parent.name}-{case}", operation)
                    if case == "locked":
                        (paths(root, operation)[0] / LOCK).touch()
                    elif case == "stage":
                        write_files(root / STAGE, {"private": b"preserve"})
                    else:
                        write_files(destination, image(identity=9) if case == "existing" else {"private": b"keep"})
                    self.invoke(root, operation, success=False)
                    if case == "stage":
                        self.assertEqual(contents(root / STAGE), {"private": b"preserve"})

    def test_atomic_publication_faults(self):
        for operation in (backup, restore):
            expected = image() if operation == backup else image(HISTORY[:4])
            for fault in ("WE", "SE", "HE", "PB", "PE", "PA", "DB", "DE", "DA"):
                with self.subTest(operation=operation, fault=fault):
                    root, destination = self.fixture(f"{operation.parent.name}-{fault}", operation)
                    self.invoke(root, operation, fault=fault)
                    if fault == "PA" or fault.startswith("D"):
                        self.assertEqual(contents(destination), expected)
                        if operation == restore:
                            with serve(compiler, server, root) as (peer, _):
                                startup(peer)
                                one(peer, MOVE, None, None, "UPDATE 1")
                                one(peer, "SELECT crank_lsn()", "crank_lsn", ["4"], "SELECT 1")
                            self.assertEqual(contents(destination), expected)
                    else:
                        self.assertFalse(destination.exists())

    def test_full_wal_and_live_key_limits(self):
        # Sixteen versions per key at both independent capacity boundaries.
        history = [(i % 4096, i // 4096 + 1, i % 7) for i in range(65536)]
        full = image(history)
        root, destination = self.fixture("full", backup, full)
        self.invoke(root, backup)
        self.assertEqual(contents(destination), full)
        root, destination = self.fixture("full-restore", restore, full, b"65536")
        destination.mkdir()
        self.invoke(root, restore)
        self.assertEqual(contents(destination), full)
        with serve(compiler, server, root) as (peer, _):
            startup(peer)
            one(peer, "SELECT crank_lsn()", "crank_lsn", ["65536"], "SELECT 1")
            one(peer, "SELECT c1 FROM data WHERE c0=4095", "c1", ["16"], "SELECT 1")
            self.error(peer, "UPDATE data SET c2=9 WHERE c0=0 AND c1=16", "53300")
        overflow = image([(i, 1, 1) for i in range(4097)])
        for operation in (backup, restore):
            root, _ = self.fixture(operation.parent.name, operation, overflow)
            self.invoke(root, operation, success=False)


if __name__ == "__main__":
    from resident import serve
    from test_pg_current import decode_error, one, query, rows, startup
    from test_pg_indexed import grouped, insert
    from unit_report import native_main
    from word_oracle import xxh64

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("generations", type=Path)
    args = parser.parse_args()
    compiler = args.compiler.resolve()
    out = args.generations.resolve()
    server = out / "pg_anchored" / "program"
    grouped_server = out / "pg_grouped" / "program"
    initializer = out / "init_anchored" / "program"
    backup = out / "backup_anchored" / "program"
    restore = out / "restore_anchored" / "program"
    native_main(argv=[__file__])
