# SPDX-License-Identifier: Apache-2.0
"""Race wide SQL reads and updates across real eight-row CBJ2 generation cutovers."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import os
from pathlib import Path
import select
import signal
import subprocess
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch


def image(lsn):
    # Key 0 goes cold after its insert. Key 3 retains its original c2 and
    # c890 across every update to the two far columns.
    record = [0] * WIDTH
    record[:3] = [0 if lsn == 1 else 3, max(1, lsn - 1), 11 if lsn == 1 else 22]
    record[890] = 100 + record[0]
    record[1420] = lsn * 17
    record[1499] = 10000 - lsn
    return record


def mutation(lsn):
    row = image(lsn)
    if lsn <= 2:
        return (f"INSERT INTO data (c0,c1,c2,c890,c1420,c1499) VALUES "
                f"({row[0]},1,{row[2]},{row[890]},{row[1420]},{row[1499]})")
    return (f"UPDATE data SET c1420={row[1420]},c1499={row[1499]} "
            f"WHERE c0=3 AND c1={row[1] - 1}")


def grouped(high):
    return [[str(row[1420]), str(row[1499])] for row in (image(1), image(high))]


@unittest.skipUnless(__name__ == "__main__", "needs native short-generation wide SQL fixtures")
class WideRotation(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix="cb-wide-rotation-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = self.root / "store"
        self.store.mkdir()

    def journal(self, gen):
        return self.store / f"j{gen:016x}"

    def write(self, peer, lsn):
        command = "INSERT 0 1" if lsn <= 2 else "UPDATE 1"
        self.assertEqual(rows(query(peer, mutation(lsn))), ([], [], [command]))

    def read(self, peer, floor):
        sql = f"SELECT c1420, SUM(c1499) FROM data GROUP BY c1420 AT LEAST LSN {floor}"
        _, data, commands = rows(query(peer, sql))
        self.assertEqual(commands, ["SELECT 2"])
        return data

    def retry(self, peer, high):
        self.assertEqual(self.read(peer, high), grouped(high))
        self.write(peer, 1)
        self.write(peer, high)
        one(peer, "SELECT crank_lsn()", "crank_lsn", [str(high)], "SELECT 1")
        self.assertEqual(self.read(peer, high), grouped(high))

    def race(self, writer, reader, start, end):
        # Each read may see either complete row, never mixed generations
        # of its columns. The next read must include the acknowledged write.
        with ThreadPoolExecutor(max_workers=1) as pool:
            for lsn in range(start, end + 1):
                barrier = Barrier(2, timeout=10)

                def concurrent_read():
                    barrier.wait()
                    return self.read(reader, lsn - 1)

                pending = pool.submit(concurrent_read)
                barrier.wait()
                self.write(writer, lsn)
                self.assertIn(pending.result(timeout=15), (grouped(lsn - 1), grouped(lsn)))
                self.assertEqual(self.read(reader, lsn), grouped(lsn))

    @contextmanager
    def pinned(self, high):
        with subprocess.Popen([build / "pinned_current/program"], cwd=self.root,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
            try:
                self.assertTrue(select.select([child.stdout], [], [], 10)[0])
                self.assertEqual(child.stdout.readline(), f"{high}\n".encode())
                yield
                result, _ = child.communicate(b"R", timeout=10)
                self.assertEqual(child.returncode, 0)
                expected = b"".join(HEADER.pack(b"CBU1", WIDTH, 0, 1, n) + VALUES.pack(*image(n))
                                    for n in (1, high))
                self.assertTrue(result == expected, "pinned full-width winners changed")
            finally:
                if child.poll() is None:
                    child.kill()

    def export(self, expected):
        result = subprocess.run([build / "export_generation/program"], cwd=self.root,
                                capture_output=True, timeout=30, check=True)
        self.assertEqual(result.stdout, f"{expected}\n".encode())

    def check_pax(self, gen):
        high = gen * SPAN
        records = [image(n) for n in range(high - SPAN + 1, high + 1)]
        descriptor = write_segment(self.root, high, gen, records)
        self.assertTrue(segment_path(self.store, gen).read_bytes() == segment_path(self.root, gen).read_bytes())
        self.assertEqual(sidecar_path(self.store, gen).read_bytes(), expected_sidecar(self.root, descriptor, WIDTH))

    def test_sql_during_publication_and_reclaim(self):
        with serve(compiler, server, self.root) as (writer, _), connect(writer) as reader:
            startup(writer)
            startup(reader)
            self.write(writer, 1)
            self.write(writer, 2)
            self.race(writer, reader, 3, SPAN)
            with self.pinned(SPAN):
                with subprocess.Popen([export_gate], cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                      env=dict(os.environ, CB_GENERATION_FAULT="WP")) as worker:
                    try:
                        wait_stopped(worker)
                        self.race(writer, reader, SPAN + 1, 2 * SPAN)
                        self.retry(writer, 2 * SPAN)
                        worker.send_signal(signal.SIGCONT)
                        self.assertEqual(worker.communicate(timeout=30), (b"1\n", b"WP"))
                        self.assertEqual(worker.returncode, 0)
                    finally:
                        if worker.poll() is None:
                            worker.kill()
                with self.pinned(2 * SPAN):
                    self.export(2)
                    self.race(writer, reader, 2 * SPAN + 1, 3 * SPAN + 1)
                    self.export(3)
                    self.assertTrue(self.journal(1).exists() and self.journal(2).exists())
                    self.assertFalse(self.journal(3).exists())
                self.export(0)
                self.assertTrue(self.journal(1).exists())
                self.assertFalse(self.journal(2).exists())
            self.export(0)
            self.assertFalse(self.journal(1).exists())
            self.assertFalse(list(self.store.glob("PIN.*")))
            for gen in (1, 2, 3):
                self.check_pax(gen)
            with self.pinned(3 * SPAN):
                self.retry(writer, 3 * SPAN + 1)
        with serve(compiler, server, self.root) as (writer, _):
            startup(writer)
            self.retry(writer, 3 * SPAN + 1)
            self.write(writer, 3 * SPAN + 2)
            self.retry(writer, 3 * SPAN + 2)

    def test_export_failure_preserves_successor(self):
        for fault in ("WT", "ME", "MA", "UE"):
            with self.subTest(fault=fault):
                for path in self.store.iterdir():
                    path.unlink()
                with serve(compiler, server, self.root) as (writer, _):
                    startup(writer)
                    for n in range(1, SPAN + 2):
                        self.write(writer, n)
                    result = subprocess.run([export_gate], cwd=self.root, capture_output=True, timeout=30,
                                            env=dict(os.environ, CB_GENERATION_FAULT=fault))
                    self.assertEqual(result.stderr, fault.encode())
                    self.assertEqual(result.returncode, 3 if fault.endswith("E") else -signal.SIGKILL)
                    if result.returncode < 0:
                        (self.store / "GENERATION.EXPORT").unlink()
                    self.write(writer, SPAN + 2)
                self.export(0 if fault in ("MA", "UE") else 1)
                self.check_pax(1)
                self.assertFalse(self.journal(1).exists())
                with serve(compiler, server, self.root) as (writer, _):
                    startup(writer)
                    self.retry(writer, SPAN + 2)

    def test_cutover_failure_never_acknowledges_early(self):
        for fault in ("CB", "CE", "CA"):
            with self.subTest(fault=fault):
                for path in self.store.iterdir():
                    path.unlink()
                trace = self.root / "trace"
                children = []
                status = 3 if fault == "CE" else -signal.SIGKILL
                with patch.dict(os.environ, CB_GENERATION_FAULT=fault), trace.open("wb") as sink:
                    with self.assertRaisesRegex(RuntimeError, f"^server exited with {status}$"):
                        with serve(compiler, server.with_name("gate"), self.root,
                                   on_start=children.append, stderr=sink) as (peer, _):
                            startup(peer)
                            for n in range(1, SPAN):
                                self.write(peer, n)
                            peer.sendall(packet(b"Q", mutation(SPAN).encode() + b"\0"))
                            children[0].wait(timeout=10)
                            reply = drain(peer)
                self.assertEqual(trace.read_bytes(), fault.encode())
                self.assertEqual(reply, b"")
                if status < 0:
                    (self.store / "VERSIONS.WRITER").unlink()
                with serve(compiler, server, self.root) as (writer, _):
                    startup(writer)
                    self.retry(writer, SPAN)
                    self.write(writer, SPAN + 1)
                    self.retry(writer, SPAN + 1)


if __name__ == "__main__":
    from resident import serve
    from test_generations import SPAN, wait_stopped
    from test_hybrid_server import drain
    from test_pg_current import one, packet, query, rows, startup
    from test_selective import expected_sidecar, sidecar_path
    from test_store import segment_path, write_segment
    from test_updates import HEADER, VALUES, WIDTH, connect
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("build", type=Path)
    args = parser.parse_args()
    compiler, build = args.compiler.resolve(), args.build.resolve()
    server = build / "pg_wide/program"
    export_gate = build / "export_generation/gate"
    native_main(argv=[__file__])
