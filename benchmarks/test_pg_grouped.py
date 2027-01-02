# SPDX-License-Identifier: Apache-2.0
"""Verify explicit SQL batches against the anchored WAL and publication barriers."""

import argparse
import os
from pathlib import Path
import select
import signal
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


def batch(changes):
    # The independent history stores resulting versions, SQL takes prior versions.
    return "BATCH " + ",".join(f"({key},{version - 1},{value})" for key, version, value in changes)


def inserts(count):
    return [(999999 - i, 1, 200 + i) for i in range(count)]


@unittest.skipUnless(__name__ == "__main__", "needs native grouped and anchored pgwire services")
class PgGrouped(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix="cb-pg-grouped-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def seed(self, name, history=()):
        root = self.root / name
        store = root / "store"
        store.mkdir(parents=True)
        subprocess.run([initializer], cwd=root, check=True, timeout=10)
        identity, = struct.unpack_from("<Q", (store / WAL).read_bytes(), 8)
        if history:
            for filename, data in image(identity, history).items():
                (store / filename).write_bytes(data)
        return root, identity

    def files(self, root, identity, history, *, grouped=True, ends=None):
        for name, data in image(identity, history).items():
            if grouped and name == HEAD:
                bitmap = bytearray((len(history) + 7) // 8)
                for high in ([len(history)] if ends is None else ends):
                    bitmap[(high - 1) // 8] |= 1 << ((high - 1) % 8)
                data = sealed(b"CBIG0002" + data[8:48] + bitmap)
            self.assertTrue((root / "store" / name).read_bytes() == data, name)

    def high(self, peer, expected):
        one(peer, "SELECT crank_lsn()", "crank_lsn", [str(expected)], "SELECT 1")

    def error(self, peer, sql, code):
        messages = query(peer, sql)
        self.assertEqual([tag for tag, _ in messages], [b"E", b"Z"], sql)
        self.assertEqual(decode_error(messages[0][1])["C"], code, sql)

    def commit(self, peer, changes):
        one(peer, batch(changes), "", None, f"BATCH {len(changes)}")

    def test_one_publication_per_batch_against_single_statement_control(self):
        for count in range(2, 33):
            with self.subTest(count=count):
                changes = inserts(count)
                root, identity = self.seed(str(count))
                trace = root / "trace"
                with trace.open("wb") as sink, serve(compiler, gate, root, stderr=sink) as (peer, _):
                    startup(peer)
                    sql = batch(changes)
                    if count == 32:
                        # Maximum SQL bytes plus Q, length word and terminal NUL.
                        sql = sql.ljust(4096)
                    one(peer, sql, "", None, f"BATCH {count}")
                    self.files(root, identity, changes)
                    self.commit(peer, changes)
                    self.files(root, identity, changes)
                    self.assertEqual(trace.read_bytes(), (ORDER + "R").encode())
        root, identity = self.seed("control")
        trace = root / "trace"
        with trace.open("wb") as sink, serve(compiler, control, root, stderr=sink) as (peer, _):
            startup(peer)
            for key, _, value in changes:
                one(peer, insert(key, value), "", None, "INSERT 0 1")
            self.files(root, identity, changes, grouped=False)
            self.assertEqual(trace.read_bytes(), ORDER.encode() * 32)

    def test_conflict_denial_and_mixed_retries_never_append_a_partial_group(self):
        first = [(17, 1, 1), (20, 1, 2)]
        mixed = [(17, 1, 1), (20, 2, 3), (81, 1, 4)]
        root, identity = self.seed("mixed")
        with serve(compiler, server, root) as (peer, _):
            startup(peer)
            self.commit(peer, first)
            for change, code in (((20, 1, 9), "40001"), ((20, 3, 3), "40001"),
                                 ((85, 2, 1), "40001"), ((1000000, 1, 2), "42501"),
                                 ((81, 2, 4), "42601")):
                self.error(peer, batch([mixed[0], mixed[2], change]), code)
                self.high(peer, 2)
                self.files(root, identity, first)
            self.error(peer, batch(inserts(33)), "54000")
            self.error(peer, "BATCH (81,0,4),(20,18446744073709551615,1)", "42601")
            self.error(peer, "BATCH (81,0,4),", "42601")
            self.commit(peer, mixed)
            self.high(peer, 4)
            self.files(root, identity, first + mixed[1:], ends=[2, 4])
        with serve(compiler, server, root) as (peer, _):
            startup(peer)
            self.commit(peer, mixed)
            self.error(peer, batch(first), "40001")
            self.error(peer, batch([mixed[0], (20, 2, 4), mixed[2]]), "40001")
            self.high(peer, 4)
            self.files(root, identity, first + mixed[1:], ends=[2, 4])
            for key, _, value in mixed:
                one(peer, f"SELECT c2 FROM data WHERE c0={key} AT LEAST LSN 4", "c2", [str(value)], "SELECT 1")

    def test_slot_admission_reserves_only_new_keys_and_never_partially_commits(self):
        history = [(i, 1, 8) for i in range(4095)]
        root, identity = self.seed("full", history)
        with serve(compiler, server, root) as (peer, _):
            startup(peer)
            self.error(peer, batch([(0, 2, 9), (4095, 1, 1), (4096, 1, 2)]), "53300")
            self.files(root, identity, history, ends=range(1, 4096))
            accepted = [(0, 2, 9), (4095, 1, 1)]
            self.commit(peer, [history[1], *accepted])
            self.commit(peer, accepted)
            self.error(peer, batch([*accepted, (4096, 1, 2)]), "53300")
            self.high(peer, 4097)
            self.files(root, identity, history + accepted, ends=[*range(1, 4096), 4097])

    def test_last_lsn_accepts_one_new_version_and_exact_retries(self):
        prior = [(17, version, 3) for version in range(1, 65536)]
        root, identity = self.seed("limit", prior)
        pending = [(17, 65536, 7), (29, 1, 9)]
        with serve(compiler, server, root) as (peer, _):
            startup(peer)
            self.error(peer, batch(pending), "53300")
            self.high(peer, 65535)
            self.commit(peer, [prior[-1], pending[1]])
            self.high(peer, 65536)
            self.error(peer, batch(pending), "53300")
        with serve(compiler, server, root) as (peer, _):
            startup(peer)
            self.commit(peer, [prior[-1], pending[1]])
            self.high(peer, 65536)
            self.files(root, identity, prior + pending[1:], ends=range(1, 65537))

    def refuse(self, root, program):
        with self.assertRaisesRegex(RuntimeError, "^server exited with 3$"):
            with serve(compiler, program, root, on_start=lambda child: child.wait(timeout=10)):
                pass

    def test_checked_upgrade_is_durable_and_ordinary_recovery_refuses_groups(self):
        first = [(17, 1, 7)]
        root, identity = self.seed("upgrade")
        ordinary = control.with_name("program")
        with serve(compiler, ordinary, root) as (peer, _):
            startup(peer)
            one(peer, insert(17, 7), "", None, "INSERT 0 1")
            self.files(root, identity, first, grouped=False)
        with serve(compiler, server, root) as (peer, _):
            startup(peer)
            self.high(peer, 1)
            self.files(root, identity, first)
        self.refuse(root, ordinary)
        self.files(root, identity, first)
        changes = inserts(2)
        with serve(compiler, server, root) as (peer, _):
            startup(peer)
            self.commit(peer, changes)
            one(peer, insert(42, 9), "", None, "INSERT 0 1")
        self.refuse(root, ordinary)
        self.files(root, identity, first + changes + [(42, 1, 9)], ends=[1, 3, 4])

    def test_legacy_and_invalid_group_heads_fail_before_tail_repair(self):
        for case, suffix in (("legacy", None), ("open", b"\x01"), ("padding", b"\x82")):
            root, identity = self.seed(case, inserts(2))
            head = root / "store" / HEAD
            wal = root / "store" / WAL
            body = head.read_bytes()[8:48]
            malformed = sealed(b"CBIG0001" + body if suffix is None else b"CBIG0002" + body + suffix)
            head.write_bytes(malformed)
            pending = wal.read_bytes() + b"x"
            wal.write_bytes(pending)
            self.refuse(root, server)
            self.assertEqual(wal.read_bytes(), pending)
            self.assertEqual(head.read_bytes(), malformed)

    def test_uncommitted_suffix_limit_is_specific_to_grouped_recovery(self):
        first = [(17, 1, 7)]
        root, identity = self.seed("suffix", first)
        path = root / "store" / WAL
        pending = image(identity, first + inserts(32))[WAL]
        path.write_bytes(pending)
        for program in (control.with_name("program"), server):
            self.refuse(root, program)
            self.assertEqual(path.read_bytes(), pending)
            self.assertEqual((root / "store" / HEAD).read_bytes(), image(identity, first)[HEAD])
        # Ordinary recovery must validate and repair before marking the store.
        path.write_bytes(image(identity, first + inserts(1))[WAL])
        with serve(compiler, server, root) as (peer, _):
            startup(peer)
            self.files(root, identity, first)
        path.write_bytes(pending + b"x")
        self.refuse(root, server)
        self.assertEqual(path.read_bytes(), pending + b"x")
        path.write_bytes(pending)
        with serve(compiler, server, root) as (peer, _):
            startup(peer)
            self.high(peer, 1)
            self.files(root, identity, first)

    def test_no_completion_or_read_before_sync_and_directory_publication(self):
        changes = inserts(32)
        for fault in ("SP", "FP"):
            with self.subTest(fault=fault):
                root, identity = self.seed(fault)
                children = []
                trace = root / "trace"
                with patch.dict(os.environ, CB_ANCHORED_FAULT=fault), trace.open("wb") as sink, serve(
                        compiler, gate, root, stderr=sink, on_start=children.append
                ) as (writer, _), connect(writer) as reader:
                    startup(writer)
                    startup(reader)
                    writer.sendall(packet(b"Q", batch(changes).encode() + b"\0"))
                    child = children[0]
                    try:
                        wait_stopped(child)
                        self.assertTrue(trace.read_bytes().endswith(fault[0].encode()))
                        reader.sendall(packet(b"Q", b"SELECT crank_lsn()\0"))
                        self.assertFalse(select.select([writer, reader], [], [], 0.1)[0])
                    finally:
                        if child.poll() is None:
                            child.send_signal(signal.SIGCONT)
                    self.assertEqual(cycle(writer), [(b"C", b"BATCH 32\0"), (b"Z", b"I")])
                    self.assertEqual(rows(cycle(reader))[1:], ([["32"]], ["SELECT 1"]))
                    self.files(root, identity, changes)

    def test_group_failures_restart_at_one_boundary_and_retry_once(self):
        first = [(17, 1, 7)]
        changes = [(17, 2, 9), *inserts(31)]
        for fault in ("WE", "WT", "SE", "HE", "ME", "PE", "PA", "DE", "FE", "RB"):
            with self.subTest(fault=fault):
                root, identity = self.seed(fault, first)
                trace = root / "trace"
                children = []
                status = 3 if fault[1] in "ET" else -signal.SIGKILL
                with self.assertRaisesRegex(RuntimeError, f"^server exited with {status}$"):
                    with patch.dict(os.environ, CB_ANCHORED_FAULT=fault), trace.open("wb") as sink, serve(
                            compiler, gate, root, stderr=sink, on_start=children.append
                    ) as (peer, _):
                        startup(peer)
                        peer.sendall(packet(b"Q", batch(changes).encode() + b"\0"))
                        reply = peer.recv(1)
                        children[0].wait(timeout=10)
                self.assertEqual(reply, b"")
                suffix = {"A": "+", "T": "/"}.get(fault[1], "")
                self.assertEqual(trace.read_bytes(), (ORDER[:ORDER.index(fault[0]) + 1] + suffix).encode())
                # The sole writer has been reaped. Only a completed HEAD
                # rename survives these process faults as a committed batch.
                (root / "store/VERSIONS.WRITER").unlink(missing_ok=True)
                committed = first + changes
                recovered = committed if fault in ("PA", "DE", "FE", "RB") else first
                for expected in (recovered, committed):
                    with serve(compiler, server, root) as (peer, _):
                        startup(peer)
                        self.high(peer, len(expected))
                        self.files(root, identity, expected, ends=[1, 33] if len(expected) == 33 else [1])
                        self.commit(peer, changes)
                        self.high(peer, 33)
                        self.files(root, identity, committed, ends=[1, 33])


if __name__ == "__main__":
    from resident import serve
    from test_generations import wait_stopped
    from test_pg_anchored import HEAD, ORDER, WAL, image, sealed
    from test_pg_current import cycle, decode_error, one, packet, query, rows, startup
    from test_pg_indexed import insert
    from test_updates import connect
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("generations", type=Path)
    args = parser.parse_args()
    compiler, out = args.compiler.resolve(), args.generations.resolve()
    initializer = out / "init_anchored/program"
    server = out / "pg_grouped/program"
    gate = out / "pg_grouped/gate"
    control = out / "pg_anchored/gate"
    native_main(argv=[__file__])
