# SPDX-License-Identifier: Apache-2.0
"""Check independent live prefix readers, statement pins and publication order."""

import argparse
import os
from pathlib import Path
import signal
import struct
import subprocess
from tempfile import TemporaryDirectory
import time
import unittest

from test_pg_current import cycle, decode_error, one, packet, query, rows, startup
from test_winner_runs import NULL, Replay, WORD, ROW, fnv64


def send(peer, statement):
    peer.sendall(packet(b"Q", statement.encode("ascii") + b"\0"))


def await_stop(child):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        pid, status = os.waitpid(child.pid, os.WUNTRACED | os.WNOHANG)
        if pid:
            if os.WIFSTOPPED(status) and os.WSTOPSIG(status) == signal.SIGSTOP:
                return
            raise AssertionError(f"unexpected child status {status}")
        time.sleep(0.005)
    raise AssertionError("child did not reach the publication gate")


@unittest.skipUnless(__name__ == "__main__", "needs native live reader, writer and publication gates")
class PgLiveReader(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix="cb-pg-live-reader-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = self.root / "store"
        self.store.mkdir()
        self.head = self.store / "LIVE.WAL"
        replay = Replay()
        replay.add(1, 10)
        replay.add(2, state=NULL)
        # Construct the immutable file using the independent Python oracle.
        (self.store / "WINNERS").write_bytes(replay.snapshot())
        subprocess.run([initializer], cwd=self.root, check=True, timeout=30)

    def image(self):
        return {p.name: (p.stat().st_ino, p.stat().st_mtime_ns, p.read_bytes())
                for p in self.store.iterdir()}

    def error(self, peer, statement, code):
        messages = query(peer, statement)
        self.assertEqual([tag for tag, _ in messages], [b"E", b"Z"])
        self.assertEqual(decode_error(messages[0][1])["C"], code)

    def reject_startup(self, status):
        with self.assertRaisesRegex(RuntimeError, f"^server exited with {status}$"):
            with serve(compiler, reader, self.root) as (peer, _):
                try:
                    startup(peer)
                except (EOFError, ConnectionResetError):
                    pass
                else:
                    self.fail("reader accepted an invalid source")

    def test_independent_readers_fences_and_no_write_authority(self):
        with serve(compiler, writer, self.root) as (primary, _):
            startup(primary)
            before = self.image()
            self.assertIn("LIVE.WRITER", before)
            with serve(compiler, reader, self.root) as (left, _), \
                    serve(compiler, reader, self.root) as (right, _):
                for peer in (left, right):
                    startup(peer)
                    one(peer, "SELECT crank_lsn()", "crank_lsn", ["2"], "SELECT 1")
                    self.error(peer, "SELECT COUNT(*) FROM data AT LEAST LSN 3", "40001")
                    self.error(peer, "SELECT SUM(c3) FROM data AT LEAST LSN 3", "42501")
                    self.error(peer, "SELECT c2 FROM data WHERE c0=1 AT LEAST LSN 3", "40001")
                    for text in (" INSERT INTO data (c0,c1,c2) VALUES (9,1,7)",
                                 "uPDate data SET c2=1 WHERE c0=1 AND c1=1",
                                 "DELETE FROM data WHERE c0=1"):
                        self.error(peer, text, "25006")
                self.assertEqual(before, self.image())
                one(primary, "UPDATE data SET c2=9 WHERE c0=2 AND c1=1", None, None, "UPDATE 1")
                one(primary, "INSERT INTO data (c0,c1,c2) VALUES (5,1,3)", None, None, "INSERT 0 1")
                for peer in (left, right):
                    one(peer, "SELECT crank_lsn()", "crank_lsn", ["4"], "SELECT 1")
                    one(peer, "SELECT SUM(c2) FROM data AT LEAST LSN 4", "sum", ["22"], "SELECT 1")
                    one(peer, "SELECT COUNT(*) FROM data WHERE c1=2 AT LEAST LSN 4",
                        "count", ["1"], "SELECT 1")
                    one(peer, "SELECT c2 FROM data WHERE c0=2 AT LEAST LSN 3",
                        "c2", ["9"], "SELECT 1")
        self.assertFalse((self.store / "LIVE.WRITER").exists())

    def test_pinned_old_head_and_visible_unacknowledged_new_head(self):
        # Construct 256 consecutive updates to key 1, ending at LSN 258.
        base, = WORD.unpack((self.store / "LIVE.BASE").read_bytes()[-8:])
        body = struct.pack("<5Q", 0x31574C43, base, 258, 2, 256)
        body += b"".join(ROW.pack(1, 2 + i, 1 + i, i, 1) for i in range(1, 257))
        self.head.write_bytes(body + WORD.pack(fnv64(body)))
        children = []
        with serve(compiler, reader.with_name("pause_reader"), self.root,
                   on_start=children.append) as (old, _), \
                serve(compiler, reader.with_name("pause_writer"), self.root,
                      on_start=children.append) as (primary, _), \
                serve(compiler, reader, self.root) as (fresh, _):
            for peer in (old, primary, fresh):
                startup(peer)
            try:
                send(old, "SELECT SUM(c2) FROM data AT LEAST LSN 258")
                await_stop(children[0])
                self.error(fresh, "SELECT SUM(c2) FROM data AT LEAST LSN 259", "40001")
                send(primary, "UPDATE data SET c2=257 WHERE c0=1 AND c1=257")
                await_stop(children[1])
                self.assertTrue((self.store / "LIVE.S0").is_file())
                one(fresh, "SELECT SUM(c2) FROM data AT LEAST LSN 259", "sum", ["257"], "SELECT 1")
                children[0].send_signal(signal.SIGCONT)
                self.assertEqual(rows(cycle(old))[1:], ([["256"]], ["SELECT 1"]))
                one(old, "SELECT crank_lsn()", "crank_lsn", ["259"], "SELECT 1")
                children[1].send_signal(signal.SIGCONT)
                self.assertEqual(rows(cycle(primary)), ([], [], ["UPDATE 1"]))
                one(old, "SELECT SUM(c2) FROM data AT LEAST LSN 259", "sum", ["257"], "SELECT 1")
            finally:
                for child in children:
                    child.send_signal(signal.SIGCONT)

        seal = self.store / "LIVE.S0"
        with serve(compiler, reader, self.root) as (peer, _):
            startup(peer)
            seal.write_bytes(seal.read_bytes()[:-1])
            self.error(peer, "SELECT crank_lsn()", "58030")
            self.error(peer, "SELECT COUNT(*) FROM data", "58030")
        self.reject_startup(3)

    def test_rejects_rewind_resealed_fork_and_damage_without_repair(self):
        original = self.head.read_bytes()
        with serve(compiler, writer, self.root) as (primary, _):
            startup(primary)
            one(primary, "UPDATE data SET c2=11 WHERE c0=1 AND c1=1", None, None, "UPDATE 1")
        current = self.head.read_bytes()
        fork = current[:64] + WORD.pack(12) + current[72:-8]
        with serve(compiler, reader, self.root) as (peer, _):
            startup(peer)
            for damaged in (original, fork + WORD.pack(fnv64(fork)), current[:-1]):
                self.head.write_bytes(damaged)
                before = self.image()
                self.error(peer, "SELECT crank_lsn()", "58030")
                self.error(peer, "SELECT SUM(c2) FROM data", "58030")
                self.assertEqual(before, self.image())
            self.head.write_bytes(current)
            one(peer, "SELECT SUM(c2) FROM data", "sum", ["11"], "SELECT 1")
            self.head.unlink()
            self.error(peer, "SELECT crank_lsn()", "58030")
        self.reject_startup(3)
        self.assertFalse(self.head.exists())

    def test_cutover_blocks_open_and_running_reader(self):
        with serve(compiler, reader, self.root) as (peer, _):
            startup(peer)
            marker = self.root / "LIVE.CUTOVER"
            marker.touch()
            self.error(peer, "SELECT crank_lsn()", "58030")
            self.reject_startup(4)
            (self.root / "online/store").mkdir(parents=True)
            marker.unlink()
            self.error(peer, "SELECT SUM(c2) FROM data", "58030")
            self.reject_startup(4)


if __name__ == "__main__":
    from resident import serve
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("build", type=Path)
    args = parser.parse_args()
    compiler = args.compiler.resolve()
    out = args.build.resolve()
    reader = out / "pg_live_reader/program"
    writer = out / "pg_live_runs/program"
    initializer = out / "live_runs_init/program"
    native_main(argv=[__file__])
