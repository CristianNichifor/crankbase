# SPDX-License-Identifier: Apache-2.0
"""Live and offline backups and named-LSN restore against independent anchored images."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


WAL = "ANCHORED.WAL"
HEAD = "ANCHORED.HEAD"
LOCK = "VERSIONS.WRITER"
STAGE = "ANCHORED.STAGE"
TARGET = "RESTORE.LSN"
MOVE = "UPDATE data SET c2=9 WHERE c0=17 AND c1=1"
HISTORY = ((17, 1, 7), (29, 1, 9), (61, 1, 7), (17, 2, 9), (17, 3, 5), (101, 1, 4))
IDENTITY = 0x1234567890ABCDEF


def image(history=HISTORY, identity=IDENTITY, *, ends=None):
    wal = bytearray(struct.pack("<8sQQ", b"CBIW0001", identity, 1))
    digest = xxh64(wal)
    for lsn, mutation in enumerate(history, 1):
        body = struct.pack("<4Q", lsn, *mutation)
        record = body + struct.pack("<Q", xxh64(body))
        digest = xxh64(struct.pack("<Q", digest) + record)
        wal.extend(record)
    head = struct.pack("<8s5Q", b"CBIH0001", identity, 1, len(history), len(wal), digest)
    if ends is not None:
        mask = sum(1 << (high - 1) for high in ends)
        head = b"CBIG0002" + head[8:] + mask.to_bytes((len(history) + 7) // 8, "little")
    return {WAL: bytes(wal), HEAD: head + struct.pack("<Q", xxh64(head))}


def write_files(folder, files):
    folder.mkdir(parents=True)
    for name, data in files.items():
        (folder / name).write_bytes(data)


def contents(folder):
    return {p.name: p.read_bytes() for p in folder.iterdir()}


def paths(root, operation):
    store, snapshot = root / "store", root / "backup"
    return (store, snapshot) if operation != restore else (snapshot, store)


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
        if operation != online and result.returncode == -signal.SIGKILL:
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

    def test_online_pins_one_head_while_two_peers_advance_past_a_full_batch(self):
        pinned = image(ends=[3, 4, 6])
        root, snapshot = self.fixture("active", online, pinned)
        with serve(compiler, grouped_server, root) as (first, _), connect(first) as second:
            startup(first)
            startup(second)
            # Ordinary backup cannot take the live writer's lock.
            self.invoke(root, backup, success=False)
            lock = root / "store" / LOCK
            inode = lock.stat().st_ino
            with subprocess.Popen([online.with_name("gate")], cwd=root,
                                  env=dict(os.environ, CB_PAUSE_BACKUP="1"),
                                  stderr=subprocess.PIPE) as child:
                try:
                    wait_stopped(child)
                    self.assertFalse(snapshot.exists())
                    self.assertFalse((root / STAGE).exists())
                    # The gate holds the original HEAD descriptor, before reading
                    # its bytes. Two commits change both WAL length and bitmap size.
                    for peer, start in ((first, 200), (second, 300)):
                        values = ",".join(f"({key},0,7)" for key in range(start, start + 32))
                        peer.sendall(packet(b"Q", f"BATCH {values}\0".encode()))
                    for peer in (first, second):
                        self.assertEqual(cycle(peer), [(b"C", b"BATCH 32\0"), (b"Z", b"I")])
                    one(first, "SELECT crank_lsn()", "crank_lsn", ["70"], "SELECT 1")
                    before = contents(root / "store")
                finally:
                    if child.poll() is None:
                        child.send_signal(signal.SIGCONT)
                _, trace = child.communicate(timeout=10)
                self.assertEqual((child.returncode, trace), (0, b"WSSHSSSPD"))
            self.assertEqual(contents(root / "store"), before)
            self.assertEqual(lock.stat().st_ino, inode)
            self.assertEqual(contents(snapshot), pinned)
            self.invoke(root, online, success=False)
            one(second, "SELECT crank_lsn()", "crank_lsn", ["70"], "SELECT 1")

        for lsn in range(8):
            with self.subTest(lsn=lsn):
                drill = self.root / str(lsn)
                shutil.copytree(snapshot, drill / "backup")
                (drill / TARGET).write_text(str(lsn))
                ends = [3, 4, 6]
                allowed = lsn == 0 or lsn in ends
                self.invoke(drill, restore, success=allowed)
                if allowed:
                    expected = image(HISTORY[:lsn], ends=[end for end in ends if end <= lsn])
                    self.assertEqual(contents(drill / "store"), expected)
                else:
                    self.assertFalse((drill / "store").exists())

    def test_online_never_promotes_an_unpublished_wal_suffix(self):
        prior = image(HISTORY[:3], ends=[3])
        committed = image((*HISTORY[:4], (29, 2, 8)), ends=[3, 5])
        for fault in ("SP", "PP", "DP"):
            with self.subTest(fault=fault):
                root, snapshot = self.fixture(fault, online, prior)
                children = []
                with patch.dict(os.environ, CB_ANCHORED_FAULT=fault), serve(
                        compiler, grouped_server.with_name("gate"), root,
                        on_start=children.append, stderr=subprocess.DEVNULL) as (peer, _):
                    startup(peer)
                    peer.sendall(packet(b"Q", b"BATCH (17,1,9),(29,1,8)\0"))
                    writer = children[0]
                    try:
                        wait_stopped(writer)
                        self.assertEqual((root / "store" / WAL).read_bytes(), committed[WAL])
                        self.invoke(root, online)
                        # Rename publishes the marker before the final sync and ACK.
                        self.assertEqual(contents(snapshot), committed if fault == "DP" else prior)
                    finally:
                        if writer.poll() is None:
                            writer.send_signal(signal.SIGCONT)
                    self.assertEqual(cycle(peer), [(b"C", b"BATCH 2\0"), (b"Z", b"I")])
                self.assertEqual(contents(root / "store"), committed)

    def test_online_corruption_and_unsupported_stores_fail_without_repair(self):
        valid = image(ends=[3, 4, 6])
        wal, head = valid[WAL], valid[HEAD]
        bad = (image(), {WAL: wal}, {HEAD: head},
               {**valid, HEAD: head[:-1]}, {**valid, WAL: wal[:-1]},
               {**valid, WAL: wal + bytes(32 * 40 + 1)},
               {**valid, WAL: wal[:-1] + bytes([wal[-1] ^ 1])},
               {**valid, HEAD: image(identity=90, ends=[3, 4, 6])[HEAD]},
               image((*HISTORY[:5], (17, 7, 42)), ends=[3, 4, 5, 6]),
               image(ends=[3, 4, 5]))
        for index, files in enumerate(bad):
            with self.subTest(index=index):
                root, destination = self.fixture(str(index), online, files)
                self.invoke(root, online, success=False)
                self.assertFalse(destination.exists())
                self.assertFalse((root / STAGE).exists())
        root, destination = self.fixture("torn", online, {**valid, WAL: wal + bytes(31)})
        self.invoke(root, online)
        self.assertEqual(contents(destination), valid)

    def test_online_destination_failures_leave_source_untouched(self):
        valid = image(ends=[3, 4, 6])
        for fault in ("WE", "HE", "PB", "PE", "PA", "DE"):
            with self.subTest(fault=fault):
                root, destination = self.fixture(fault, online, valid)
                self.invoke(root, online, fault=fault)
                if fault in ("PA", "DE"):
                    self.assertEqual(contents(destination), valid)
                else:
                    self.assertFalse(destination.exists())

    def test_grouped_history_cannot_be_split_or_downgraded(self):
        live = self.root / "grouped"
        store = live / "store"
        store.mkdir(parents=True)
        subprocess.run([initializer], cwd=live, timeout=10, check=True)
        with serve(compiler, grouped_server, live) as (peer, _):
            startup(peer)
            one(peer, "BATCH (17,0,7),(29,0,9)", "", None, "BATCH 2")
            one(peer, "SELECT crank_lsn()", "crank_lsn", ["2"], "SELECT 1")
            # Retried key 17 consumes no LSN. The second commit ends at 4.
            one(peer, "BATCH (17,0,7),(61,0,7),(29,1,6)", "", None, "BATCH 3")
            one(peer, "SELECT crank_lsn()", "crank_lsn", ["4"], "SELECT 1")
        identity, = struct.unpack_from("<Q", (store / WAL).read_bytes(), 8)
        history = (*HISTORY[:3], (29, 2, 6))
        complete = image(history, identity, ends=[2, 4])
        self.assertEqual(contents(store), complete)
        self.invoke(live, backup)
        self.assertEqual(contents(live / "backup"), complete)
        for high in range(5):
            with self.subTest(high=high):
                drill = self.root / str(high)
                shutil.copytree(live / "backup", drill / "backup")
                (drill / TARGET).write_text(f"{high}\n")
                self.invoke(drill, restore, success=high % 2 == 0)
                self.assertFalse((drill / STAGE).exists())
                if high % 2:
                    continue
                expected = image(history[:high], identity, ends=range(2, high + 1, 2))
                self.assertEqual(contents(drill / "store"), expected)
                with serve(compiler, grouped_server, drill) as (peer, _):
                    startup(peer)
                    one(peer, "SELECT crank_lsn()", "crank_lsn", [str(high)], "SELECT 1")
                    if high == 2:
                        one(peer, "BATCH (17,0,7),(29,0,9)", "", None, "BATCH 2")
                        one(peer, "SELECT crank_lsn()", "crank_lsn", ["2"], "SELECT 1")
                        one(peer, "SELECT c2 FROM data WHERE c0=29", "c2", ["9"], "SELECT 1")
                        one(peer, "SELECT c2 FROM data WHERE c0=61", "c2", [], "SELECT 0")
                self.assertEqual(contents(drill / "store"), expected)

    def test_reject_ambiguous_malformed_or_corrupt_group_bitmap(self):
        valid = image(ends=[3, 4, 6])
        def seal(body):
            return body + struct.pack("<Q", xxh64(body))
        header = valid[HEAD][:48]
        cases = [
            seal(b"CBIG0001" + header[8:]),
            seal(header),                       # missing bitmap
            seal(header + b"\x20"),            # repeated key in one batch
            seal(header + b"\x08"),            # missing final commit
            seal(header + b"\xa8"),            # set beyond LSN 6
            seal(header + b"\x28\x00"),        # superfluous byte
            header + b"\x28" + valid[HEAD][-8:],  # changed bit, old digest
        ]
        for operation in (backup, restore):
            for i, head in enumerate(cases):
                with self.subTest(operation=operation, case=i):
                    files = {**valid, HEAD: head}
                    root, _ = self.fixture(f"{operation.parent.name}-{i}", operation, files)
                    self.invoke(root, operation, success=False)
                    self.assertFalse((root / STAGE).exists())
            too_many = image([(i, 1, 8) for i in range(33)], ends=[33])
            root, _ = self.fixture(operation.parent.name, operation, too_many, b"33")
            self.invoke(root, operation, success=False)

    def test_group_crash_before_and_after_publication(self):
        full = image(ends=[3, 4, 6])
        restored = image(HISTORY[:4], ends=[3, 4])
        for operation in (backup, restore):
            for fault in ("HE", "PB", "PA", "DE"):
                with self.subTest(operation=operation, fault=fault):
                    root, destination = self.fixture(f"{operation.parent.name}-{fault}", operation, full)
                    self.invoke(root, operation, fault=fault)
                    if fault in ("PA", "DE"):
                        self.assertEqual(contents(destination), full if operation == backup else restored)
                        if operation == restore:
                            with serve(compiler, grouped_server, root) as (peer, _):
                                startup(peer)
                                one(peer, MOVE, None, None, "UPDATE 1")
                                one(peer, "SELECT crank_lsn()", "crank_lsn", ["4"], "SELECT 1")
                            self.assertEqual(contents(destination), restored)
                    else:
                        self.assertFalse(destination.exists())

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

    def test_object_cli_plain_and_grouped_restore(self):
        directory = self.root / "objects"
        directory.mkdir()
        tool = [sys.executable, transfer.__file__, "--objects", directory, "--restore-tool", restore]
        for kind, ends in (("plain", None), ("batch", [3, 4, 6])):
            root, snapshot = self.fixture(kind, backup, image(ends=ends))
            self.invoke(root, backup)
            digest = subprocess.check_output([*tool, "publish", snapshot], text=True, timeout=10).strip()
            raw = (directory / f"manifest-{digest}").read_bytes()
            self.assertEqual(hashlib.sha256(raw).hexdigest(), digest)
            for name, data in contents(snapshot).items():
                expected = {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
                self.assertEqual(json.loads(raw)["files"][name], expected)
            destination = root / "drill"
            subprocess.run([*tool, "restore", digest, "4", destination], capture_output=True,
                           check=True, timeout=10)
            expected = image(HISTORY[:4], ends=[3, 4] if ends else None)
            self.assertEqual(contents(destination / "store"), expected)
            with serve(compiler, grouped_server if ends else server, destination) as (peer, _):
                startup(peer)
                one(peer, "SELECT crank_lsn()", "crank_lsn", ["4"], "SELECT 1")
            with self.assertRaises(FileExistsError):
                transfer.restore(transfer.LocalObjects(directory), digest, 0, destination, restore)
            self.assertEqual(contents(destination / "store"), expected)
            if ends:
                with self.assertRaises(subprocess.CalledProcessError):
                    transfer.restore(transfer.LocalObjects(directory), digest, 2, root / "split", restore)
                self.assertFalse((root / "split").exists())
        # Both histories share one WAL. The two HEADs and manifests differ.
        self.assertEqual(len(list(directory.glob("blob-*"))), 3)
        self.assertEqual(len(list(directory.glob("manifest-*"))), 2)

    def test_object_interruption_reuse_and_conflict(self):
        class Interrupted(transfer.LocalObjects):
            def put_if_absent(self, key, data):
                if key.startswith("manifest-"):
                    raise OSError("interrupted publication")
                super().put_if_absent(key, data)

        directory = self.root / "objects"
        directory.mkdir()
        objects = transfer.LocalObjects(directory)
        root, snapshot = self.fixture("source", backup)
        self.invoke(root, backup)
        with self.assertRaisesRegex(OSError, "interrupted"):
            transfer.publish(Interrupted(directory), snapshot, restore)
        self.assertEqual(len(list(directory.glob("blob-*"))), 2)
        self.assertEqual(list(directory.glob("manifest-*")), [])
        blob = next(directory.glob("blob-*"))
        original = blob.read_bytes()
        damaged = original[:-1] + bytes([original[-1] ^ 1])
        blob.write_bytes(damaged)
        with self.assertRaises(ValueError):
            transfer.publish(objects, snapshot, restore)
        self.assertEqual(blob.read_bytes(), damaged)
        self.assertEqual(list(directory.glob("manifest-*")), [])
        blob.write_bytes(original)
        digest = transfer.publish(objects, snapshot, restore)
        inodes = {p.name: p.stat().st_ino for p in directory.iterdir()}
        self.assertEqual(transfer.publish(objects, snapshot, restore), digest)
        self.assertEqual(inodes, {p.name: p.stat().st_ino for p in directory.iterdir()})
        self.assertEqual(contents(snapshot), image())

    def test_object_corruption_and_incomplete_download_never_publish(self):
        directory = self.root / "objects"
        directory.mkdir()
        objects = transfer.LocalObjects(directory)
        root, snapshot = self.fixture("source", backup)
        self.invoke(root, backup)
        digest = transfer.publish(objects, snapshot, restore)
        destination = root / "download"
        for path in list(directory.iterdir()):
            original = path.read_bytes()
            for bad in (original[:-1], original + b"x", bytes([original[0] ^ 1]) + original[1:]):
                path.write_bytes(bad)
                with self.assertRaises(ValueError):
                    transfer.restore(objects, digest, 4, destination, restore)
                self.assertFalse(destination.exists())
            path.unlink()
            with self.assertRaises(FileNotFoundError):
                transfer.restore(objects, digest, 4, destination, restore)
            self.assertFalse(destination.exists())
            path.write_bytes(original)
        path = snapshot / WAL
        path.write_bytes(path.read_bytes()[:-40])
        with self.assertRaises(subprocess.CalledProcessError):
            transfer.publish(objects, snapshot, restore)
        self.assertEqual(len(list(directory.iterdir())), 3)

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
        grouped_full = image(history, ends=range(32, 65537, 32))
        for operation in (backup, online, restore):
            root, destination = self.fixture(operation.parent.name + "-grouped", operation, grouped_full, b"65536")
            self.invoke(root, operation)
            self.assertEqual(contents(destination), grouped_full)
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
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
    import anchored_objects as transfer
    sys.path.pop(0)
    from resident import serve
    from test_generations import wait_stopped
    from test_pg_current import cycle, decode_error, one, packet, query, rows, startup
    from test_updates import connect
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
    online = out / "backup_online" / "program"
    native_main(argv=[__file__])
