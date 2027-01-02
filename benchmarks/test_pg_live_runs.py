# SPDX-License-Identifier: Apache-2.0
"""Verify live pgwire winner runs and the durable bounded delta tail."""

import argparse
from copy import deepcopy
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

from test_pg_current import (decode_error, one, query, rows, startup)
from test_winner_runs import DELETED, NULL, Replay

BIGINT_MAX = (1 << 63) - 1
BASE_KEYS = 65537
TAIL_LIMIT = 256


@unittest.skipUnless(__name__ == "__main__", "needs native winner index, live initializer and pg_live_runs")
class PgLiveRuns(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix="cb-pg-live-runs-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = self.root / "store"
        self.store.mkdir()

    def publish(self, replay):
        result = subprocess.run([builder], cwd=self.store, input=b"B" + replay.events,
                                capture_output=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr[:240])
        self.assertEqual(result.stdout, replay.status())
        return (self.store / "WINNERS").read_bytes()

    def initialize(self):
        result = subprocess.run([initializer], cwd=self.root, capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr[:240])

    def fail_service(self, status=3):
        with self.assertRaisesRegex(RuntimeError, f"^server exited with {status}$"):
            with serve(compiler, service, self.root) as (peer, _):
                try:
                    startup(peer)
                except EOFError:
                    pass
                else:
                    self.fail("pg_live_runs served a damaged or mismatched snapshot")

    def point(self, peer, replay, key):
        statement = f"SELECT c0,c1,c2 FROM data WHERE c0={key}"
        messages = query(peer, statement)
        descriptions, data, commands = rows(messages)
        self.assertEqual(descriptions, [[(name, 0, 0, 20, 8, -1, 0)
                                         for name in ("c0", "c1", "c2")]], statement)
        current = replay.latest.get(key)
        if current is None or current[4] == DELETED:
            expected = []
        else:
            expected = [[str(key), str(current[2]), None if current[4] == NULL else str(current[3])]]
        self.assertEqual(data, expected, statement)
        self.assertEqual(commands, [f"SELECT {len(expected)}"], statement)

    def error(self, peer, statement, code):
        messages = query(peer, statement)
        self.assertEqual([tag for tag, _ in messages], [b"E", b"Z"], statement)
        self.assertEqual(decode_error(messages[0][1]).get("C"), code, statement)

    def write(self, peer, statement, command):
        messages = query(peer, statement)
        self.assertEqual(rows(messages), ([], [], [command]), statement)

    def test_large_persistent_runs_live_tail_retries_capacity_and_restart(self):
        replay = Replay()
        # A permutation spreads adjacent keys across sealed, sorted runs.
        for i in range(BASE_KEYS):
            replay.add((i * 4051) % BASE_KEYS, 1000 + i)
        replay.add(0, state=DELETED)
        replay.add(1, state=NULL)
        replay.add(2, 0)
        winners = self.publish(replay)
        self.initialize()
        self.assertTrue((self.store / "LIVE.BASE").is_file())
        self.assertTrue((self.store / "LIVE.WAL").is_file())

        initial_high = len(replay.events) // 40
        initial_live = sum(row[4] != DELETED for row in replay.latest.values())
        with serve(compiler, service, self.root) as (writer, _):
            startup(writer)
            with connect(writer) as reader:
                startup(reader)
                one(reader, "SELECT crank_lsn()", "crank_lsn", [str(initial_high)], "SELECT 1")
                for key in (0, 1, 2, 4095, 4096, 65535, 65536):
                    self.point(reader, replay, key)

                # Deletion and NULL states in the persistent runs remain distinct.
                self.assertEqual(initial_live, BASE_KEYS - 1)
                self.point(reader, replay, 0)
                self.point(reader, replay, 1)

                # NULL rows can be updated, while inserts require an absent key.
                self.write(writer, "UPDATE data SET c2=77 WHERE c0=1 AND c1=2", "UPDATE 1")
                replay.add(1, 77)
                self.point(reader, replay, 1)
                self.write(writer, f"UPDATE data SET c2=500 WHERE c0=5 AND c1={replay.latest[5][2]}", "UPDATE 1")
                replay.add(5, 500)
                previous_high = len(replay.events) // 40
                one(reader, "SELECT crank_lsn()", "crank_lsn", [str(previous_high)], "SELECT 1")

                # Retries, including one after supersession, are idempotent.
                self.write(writer, "UPDATE data SET c2=500 WHERE c0=5 AND c1=1", "UPDATE 1")
                one(reader, "SELECT crank_lsn()", "crank_lsn", [str(previous_high)], "SELECT 1")
                self.write(writer, "UPDATE data SET c2=501 WHERE c0=5 AND c1=2", "UPDATE 1")
                replay.add(5, 501)
                after_second = len(replay.events) // 40
                self.write(writer, "UPDATE data SET c2=500 WHERE c0=5 AND c1=1", "UPDATE 1")
                one(reader, "SELECT crank_lsn()", "crank_lsn", [str(after_second)], "SELECT 1")
                self.error(writer, "UPDATE data SET c2=999 WHERE c0=5 AND c1=1", "40001")

                new_key = BASE_KEYS
                self.write(writer, f"INSERT INTO data (c0,c1,c2) VALUES ({new_key},1,17)", "INSERT 0 1")
                replay.add(new_key, 17)
                self.write(writer, f"INSERT INTO data (c0,c1,c2) VALUES ({new_key},1,17)", "INSERT 0 1")
                self.write(writer, f"UPDATE data SET c2=18 WHERE c0={new_key} AND c1=1", "UPDATE 1")
                replay.add(new_key, 18)
                self.write(writer, f"INSERT INTO data (c0,c1,c2) VALUES ({new_key},1,17)", "INSERT 0 1")
                self.assertEqual(len(replay.events) // 40, after_second + 2)
                self.point(reader, replay, new_key)

                # Older minimum watermark is accepted but reads the durable
                # current winner; a future watermark is a serialization error.
                one(reader, f"SELECT c2 FROM data WHERE c0={new_key} AT LEAST LSN {initial_high}",
                    "c2", ["18"], "SELECT 1")
                self.error(reader, f"SELECT c2 FROM data WHERE c0={new_key} AT LEAST LSN {after_second + 100}",
                           "40001")

                # Fill the remaining journal slots with distinct successful
                # inserts. Exact retries above consumed no capacity.
                successful = len(replay.events) // 40 - initial_high
                for offset in range(TAIL_LIMIT - successful):
                    key = BASE_KEYS + 1 + offset
                    self.write(writer, f"INSERT INTO data (c0,c1,c2) VALUES ({key},1,{offset})", "INSERT 0 1")
                    replay.add(key, offset)
                full_high = len(replay.events) // 40
                one(reader, "SELECT crank_lsn()", "crank_lsn", [str(full_high)], "SELECT 1")
                self.error(writer, f"INSERT INTO data (c0,c1,c2) VALUES ({BASE_KEYS + TAIL_LIMIT + 1},1,9)",
                           "53300")
                one(reader, "SELECT crank_lsn()", "crank_lsn", [str(full_high)], "SELECT 1")

        # The complete bounded live tail survives process restart and still
        # overlays the immutable winner-run prefix.
        with serve(compiler, service, self.root) as (peer, _):
            startup(peer)
            one(peer, "SELECT crank_lsn()", "crank_lsn", [str(full_high)], "SELECT 1")
            for key in (1, 5, new_key, BASE_KEYS + TAIL_LIMIT - 1):
                self.point(peer, replay, key)
            self.assertEqual((self.store / "WINNERS").read_bytes(), winners)

    def test_binding_and_corrupt_state_fail_closed(self):
        replay = Replay()
        replay.add(10, 7)
        replay.add(11, state=DELETED)
        replay.add(12, state=NULL)
        winners = self.publish(replay)
        self.initialize()

        for filename in ("LIVE.BASE", "LIVE.WAL"):
            path = self.store / filename
            original = path.read_bytes()
            damaged = bytearray(original)
            damaged[-1] ^= 0x80
            path.write_bytes(damaged)
            with self.subTest(file=filename):
                self.fail_service()
            path.write_bytes(original)

        # A valid but different immutable winner snapshot cannot be paired
        # with the already-published live base/wal binding.
        changed = deepcopy(replay)
        changed.add(10, 8)
        replacement = self.publish(changed)
        self.assertNotEqual(replacement, winners)
        self.fail_service()
        (self.store / "WINNERS").write_bytes(winners)
        with serve(compiler, service, self.root) as (peer, _):
            startup(peer)
            self.point(peer, replay, 10)
            self.point(peer, replay, 11)
            self.point(peer, replay, 12)


if __name__ == "__main__":
    from resident import serve
    from test_updates import connect
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("build", type=Path)
    args = parser.parse_args()
    compiler = args.compiler.resolve()
    out = args.build.resolve()
    builder = out / "winner_index" / "program"
    initializer = out / "live_runs_init" / "program"
    service = out / "pg_live_runs" / "program"
    native_main(argv=[__file__])
