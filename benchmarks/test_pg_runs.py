# SPDX-License-Identifier: Apache-2.0
"""Check SQL point reads against replay and pin publication across sessions."""

import argparse
from copy import deepcopy
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

BIGINT_MAX = (1 << 63) - 1


@unittest.skipUnless(__name__ == "__main__", "needs native winner index and pg_runs")
class PgRuns(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cb-pg-runs-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = self.root / "store"
        self.store.mkdir()

    def publish(self, replay):
        result = subprocess.run([builder], cwd=self.store, input=b"B" + replay.events,
                                capture_output=True, timeout=90)
        self.assertEqual(result.returncode, 0, result.stderr[:240])
        self.assertEqual(result.stdout, replay.status())
        return (self.store / "WINNERS").stat().st_ino

    def error(self, peer, sql, code):
        messages = query(peer, sql)
        self.assertEqual([tag for tag, _ in messages], [b"E", b"Z"], sql)
        self.assertEqual(decode_error(messages[0][1])["C"], code, sql)

    def point(self, peer, replay, key, suffix=""):
        sql = f"SELECT c0,c1,c2 FROM data WHERE c0={key}{suffix}"
        descriptions, data, commands = rows(query(peer, sql))
        self.assertEqual(descriptions, [[(name, 0, 0, 20, 8, -1, 0)
                                         for name in ("c0", "c1", "c2")]], sql)
        expected = []
        row = replay.latest.get(key)
        if row and row[4] != DELETED:
            expected.append([str(key), str(row[2]), None if row[4] == NULL else str(row[3])])
        self.assertEqual(data, expected, sql)
        self.assertEqual(commands, [f"SELECT {len(expected)}"], sql)

    def test_points_across_runs(self):
        replay = Replay()
        for start in range(0, 65536, LIMIT):
            for key in reversed(range(start, start + LIMIT)):
                replay.add(key, 13 * key + 1)
        replay.add(65536, 0)
        replay.add(BIGINT_MAX, BIGINT_MAX)
        replay.add(BIGINT_MAX + 1, 10)
        replay.add(0, state=DELETED)
        replay.add(LIMIT, state=NULL)
        replay.add(127, 17)
        self.assertEqual(len(replay.latest), 65539)
        self.publish(replay)
        high = len(replay.events) // ROW.size
        with serve(compiler, server, self.root) as (peer, _):
            startup(peer)
            one(peer, "SELECT crank_lsn()", "crank_lsn", [str(high)], "SELECT 1")
            for run in replay.runs:
                for key in (min(run), max(run), min(run) + 128):
                    self.point(peer, replay, key)
            for key in (127, 65536, 65537, BIGINT_MAX):
                self.point(peer, replay, key, f" LIMIT 1 AT LEAST LSN {high}")
            one(peer, "SELECT c2 FROM data WHERE c0=4096", "c2", [None], "SELECT 1")
            one(peer, "SELECT c2 FROM data WHERE c0=0", "c2", [], "SELECT 0")
            self.error(peer, f"SELECT c2 FROM data WHERE c0={BIGINT_MAX + 1}", "22003")

    def test_grants_and_projection_range(self):
        replay = Replay()
        replay.add(7, BIGINT_MAX + 1)
        self.publish(replay)
        with serve(compiler, server, self.root) as (peer, _):
            startup(peer)
            for key in (7, 8):
                self.error(peer, f"SELECT c3 FROM data WHERE c0={key}", "42501")
            self.error(peer, "SELECT c2 FROM data WHERE c0=7", "22003")
            self.error(peer, "SELECT c0,c1,c2 FROM data WHERE c0=7", "22003")
            self.error(peer, "SELECT c3 FROM data WHERE c0=7 AT LEAST LSN 2", "42501")
            self.error(peer, "UPDATE data SET c2=1 WHERE c0=7 AND c1=1", "0A000")
            one(peer, "SELECT c0 FROM data WHERE c0=7", "c0", ["7"], "SELECT 1")
            one(peer, "SELECT c1 FROM data WHERE c0=7", "c1", ["1"], "SELECT 1")
            one(peer, "SELECT c1499 FROM data WHERE c0=7", "c1499", ["0"], "SELECT 1")
            one(peer, "SELECT crank_lsn()", "crank_lsn", ["1"], "SELECT 1")

    def test_damaged_snapshot_fails_before_serving(self):
        replay = Replay()
        replay.add(0, 5)
        self.publish(replay)
        path = self.store / "WINNERS"
        damaged = bytearray(path.read_bytes())
        damaged[24] ^= 1
        path.write_bytes(damaged)
        with self.assertRaisesRegex(RuntimeError, "^server exited with 3$"):
            with serve(compiler, server, self.root) as (peer, _):
                startup(peer)
                self.fail("service accepted a corrupt winner run")
        self.assertEqual(path.read_bytes(), damaged)

    def test_publication_requires_service_restart(self):
        old = Replay()
        old.add(1, 17)
        old.add(2, 29)
        old.add(2, state=DELETED)
        old.add(3, state=NULL)
        inode = self.publish(old)
        new = deepcopy(old)
        new.add(1, state=DELETED)
        new.add(2, 42)
        new.add(3, 0)
        new.add(4, state=NULL)
        with serve(compiler, server, self.root) as (first, _):
            startup(first)
            self.point(first, old, 1)
            self.assertNotEqual(self.publish(new), inode)
            with connect(first) as second:
                startup(second)
                for peer in (first, second):
                    one(peer, "SELECT crank_lsn()", "crank_lsn", ["4"], "SELECT 1")
                    self.error(peer, "SELECT c2 FROM data WHERE c0=2 AT LEAST LSN 5", "40001")
                    for key in new.latest:
                        self.point(peer, old, key, " AT LEAST LSN 4")
        with serve(compiler, server, self.root) as (peer, _):
            startup(peer)
            one(peer, "SELECT crank_lsn()", "crank_lsn", ["8"], "SELECT 1")
            for key in new.latest:
                self.point(peer, new, key, " AT LEAST LSN 8")


if __name__ == "__main__":
    from resident import serve
    from test_pg_current import decode_error, one, query, rows, startup
    from test_updates import connect
    from test_winner_runs import DELETED, LIMIT, NULL, ROW, Replay
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("builder", type=Path)
    parser.add_argument("server", type=Path)
    args = parser.parse_args()
    compiler = args.compiler.resolve()
    builder = args.builder.resolve()
    server = args.server.resolve()
    native_main(argv=[__file__])
