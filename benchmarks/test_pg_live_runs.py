# SPDX-License-Identifier: Apache-2.0
"""Verify live pgwire winner runs and the durable bounded delta tail."""

import argparse
import os
import shutil
import signal
import struct
from unittest.mock import patch
from copy import deepcopy
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

from test_pg_run_groups import check_group
from test_pg_current import (decode_error, one, query, rows, startup)
from test_winner_runs import DELETED, NULL, Replay, WORD, ROW, fnv64

BIGINT_MAX = (1 << 63) - 1
BASE_KEYS = 65537
WINDOW = 256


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

    def aggregates(self, peer, replay):
        for function in ("sum", "count", "avg"):
            check_group(self, peer, replay, 1, function)
        high = len(replay.events) // ROW.size
        current = [row for key, row in replay.latest.items()
                   if row[4] != DELETED and key <= BIGINT_MAX]
        for where, filtered in (
            ("", current),
            (" WHERE c1>1", [row for row in current if row[2] > 1]),
            (" WHERE c2=500", [row for row in current if row[4] != NULL and row[3] == 500]),
            (" WHERE c0=5", [row for row in current if row[0] == 5]),
            (" WHERE c2<>7", [row for row in current if row[4] != NULL and row[3] != 7]),
        ):
            values = [row[3] for row in filtered if row[4] != NULL]
            suffix = f" FROM data{where} AT LEAST LSN {high}"
            one(peer, "SELECT COUNT(*)" + suffix, "count", [str(len(filtered))], "SELECT 1")
            one(peer, "SELECT SUM(c2)" + suffix, "sum", [str(sum(values)) if values else None], "SELECT 1")

    def test_conditional_delete_restart_retries_and_compaction(self):
        replay = Replay()
        replay.add(1, 123)
        replay.add(2, state=NULL)
        replay.add(3, state=DELETED)
        self.publish(replay)
        self.initialize()
        delete = " dElEtE FrOm DATA WHERE c0=1 AND c1=2;"
        zero = "UPDATE data SET c2=0 WHERE c0=1 AND c1=1"
        with serve(compiler, service, self.root) as (peer, _):
            startup(peer)
            wal = self.store / "LIVE.WAL"
            empty = wal.read_bytes()
            for statement, code in (
                ("DELETE FROM data", "42601"),
                ("DELETE FROM data WHERE c0=1", "42601"),
                ("DELETE FROM data WHERE c0=1 AND c1=0", "42601"),
                ("DELETE FROM other WHERE c0=1 AND c1=1", "42P01"),
                ("DELETE FROM data WHERE c0=1 AND c1=1; SELECT c2 FROM data", "0A000"),
                (f"DELETE FROM data WHERE c0=1 AND c1={BIGINT_MAX}", "22003"),
                (f"DELETE FROM data WHERE c0={BIGINT_MAX + 1} AND c1=1", "42501"),
                ("DELETE FROM data WHERE c0=3 AND c1=1", "40001"),
                ("DELETE FROM data WHERE c0=4 AND c1=1", "40001"),
                (delete, "40001"),
            ):
                self.error(peer, statement, code)
            self.assertEqual(wal.read_bytes(), empty)
            self.write(peer, zero, "UPDATE 1")
            replay.add(1, 0)
            self.error(peer, "DELETE FROM data WHERE c0=1 AND c1=1", "40001")
            self.write(peer, delete, "DELETE 1")
            replay.add(1, state=DELETED)
            self.write(peer, "DELETE FROM data WHERE c0=2 AND c1=1", "DELETE 1")
            replay.add(2, state=DELETED)
            self.aggregates(peer, replay)
            committed = wal.read_bytes()
            self.assertEqual(committed[:4], b"CLW3")
            self.assertEqual(committed[40:-8], replay.events[3 * ROW.size:])
        with serve(compiler, service, self.root) as (peer, _):
            startup(peer)
            self.write(peer, delete, "DELETE 1")
            self.write(peer, zero, "UPDATE 1")  # Superseded operation, never reapplied.
            self.error(peer, "UPDATE data SET c2=0 WHERE c0=1 AND c1=2", "40001")
            self.error(peer, "UPDATE data SET c2=42 WHERE c0=1 AND c1=3", "40001")
            self.error(peer, "INSERT INTO data (c0,c1,c2) VALUES (1,1,1)", "40001")
            self.assertEqual(wal.read_bytes(), committed)
            for key in (1, 2):
                self.point(peer, replay, key)
            self.aggregates(peer, replay)
        rebased = self.compact(self.root)
        self.assertEqual((rebased / "store" / "WINNERS").read_bytes(), replay.snapshot())
        with serve(compiler, service, rebased) as (peer, _):
            startup(peer)
            self.error(peer, delete, "40001")  # Retry identity expired at checkpoint.
            self.error(peer, "DELETE FROM data WHERE c0=1 AND c1=3", "40001")
            self.error(peer, "INSERT INTO data (c0,c1,c2) VALUES (1,1,1)", "40001")
            self.error(peer, "UPDATE data SET c2=9 WHERE c0=2 AND c1=2", "40001")
            self.point(peer, replay, 1)
            self.write(peer, "INSERT INTO data (c0,c1,c2) VALUES (4,1,1)", "INSERT 0 1")
            replay.add(4, 1)
            one(peer, "SELECT crank_lsn()", "crank_lsn", ["7"], "SELECT 1")
            self.aggregates(peer, replay)

    def test_delete_legacy_cutover_and_prepared_catchup(self):
        legacy = self.image(1)
        self.tool(prepare)
        statement = "DELETE FROM data WHERE c0=1 AND c1=1"
        with serve(compiler, service, self.root) as (peer, _):
            startup(peer)
            self.write(peer, statement, "DELETE 1")
            self.assertEqual((self.store / "LIVE.S0").read_bytes(), legacy)
            self.assertEqual((self.store / "LIVE.WAL").read_bytes()[:4], b"CLW4")
        with serve(compiler, service, self.root) as (peer, _):
            startup(peer)
            self.write(peer, statement, "DELETE 1")
            one(peer, "SELECT COUNT(*) FROM data", "count", ["255"], "SELECT 1")
        self.tool(finalize)
        with serve(compiler, service, self.root / "online") as (peer, _):
            startup(peer)
            self.write(peer, statement, "DELETE 1")
            one(peer, "SELECT crank_lsn()", "crank_lsn", ["257"], "SELECT 1")
            one(peer, "SELECT COUNT(*) FROM data WHERE c0=1", "count", ["0"], "SELECT 1")
            self.error(peer, "UPDATE data SET c2=0 WHERE c0=1 AND c1=1", "40001")

    def test_reject_unsupported_or_inconsistent_delete_histories(self):
        replay = Replay()
        replay.add(1, 7)
        self.publish(replay)
        self.initialize()
        base, = WORD.unpack((self.store / "LIVE.BASE").read_bytes()[-8:])
        tombstone = ROW.pack(1, 2, 2, 0, DELETED)
        for magic, live, payload in (
            (b"CLW1", 0, tombstone),
            (b"CLW4", 0, tombstone),
            (b"CLW3", 1, tombstone),
            (b"CLW3", 1, ROW.pack(1, 2, 2, 0, 1)),
            (b"CLW3", 0, ROW.pack(1, 2, 2, 7, DELETED)),
            (b"CLW3", 1, ROW.pack(2, 2, 1, 0, DELETED)),
            (b"CLW3", 0, tombstone + ROW.pack(1, 3, 3, 0, DELETED)),
            (b"CLW3", 1, tombstone + ROW.pack(1, 3, 3, 7, 1)),
        ):
            count = len(payload) // ROW.size
            body = struct.pack("<8s4Q", magic, base, 1 + count, live, count) + payload
            (self.store / "LIVE.WAL").write_bytes(body + WORD.pack(fnv64(body)))
            self.fail_service()

    def test_empty_aggregate_and_zero(self):
        replay = Replay()
        self.publish(replay)
        self.initialize()
        with serve(compiler, service, self.root) as (peer, _):
            startup(peer)
            self.aggregates(peer, replay)
            self.write(peer, "INSERT INTO data (c0,c1,c2) VALUES (0,1,0)", "INSERT 0 1")
            replay.add(0, 0)
            self.aggregates(peer, replay)

    def test_aggregate_visibility_nulls_grants_ranges_and_checked_pages(self):
        replay = Replay()
        replay.add(1, state=NULL)
        replay.add(5, state=DELETED)
        replay.add(BIGINT_MAX + 1, BIGINT_MAX)
        self.publish(replay)
        self.initialize()
        with serve(compiler, service, self.root) as (peer, _):
            startup(peer)
            self.aggregates(peer, replay)
            self.error(peer, "SELECT SUM(c3) FROM data AT LEAST LSN 99", "42501")
            self.error(peer, "SELECT COUNT(*) FROM data WHERE c3=7", "42501")
            self.error(peer, "SELECT SUM(c2) FROM data AT LEAST LSN 99", "40001")
            self.error(peer, "SELECT SUM(c0) FROM data", "0A000")
            self.error(peer, f"SELECT COUNT(*) FROM data WHERE c0={BIGINT_MAX + 1}", "22003")
            one(peer, "SELECT COUNT(*) FROM data LIMIT 0", "count", [], "SELECT 0")
            self.write(peer, f"INSERT INTO data (c0,c1,c2) VALUES (10,1,{BIGINT_MAX})", "INSERT 0 1")
            one(peer, "SELECT SUM(c2) FROM data", "sum", [str(BIGINT_MAX)], "SELECT 1")
            self.write(peer, "UPDATE data SET c2=1 WHERE c0=1 AND c1=1", "UPDATE 1")
            self.error(peer, "SELECT SUM(c2) FROM data", "22003")
            one(peer, "SELECT SUM(c2) FROM data WHERE c0=1", "sum", ["1"], "SELECT 1")
            one(peer, "SELECT COUNT(*) FROM data", "count", ["2"], "SELECT 1")
            with (self.store / "WINNERS").open("r+b") as f:
                f.write(b"BAD")
            self.error(peer, "SELECT COUNT(*) FROM data WHERE c3=1", "42501")
            self.error(peer, "SELECT COUNT(*) FROM data AT LEAST LSN 99", "40001")
            self.error(peer, "SELECT COUNT(*) FROM data", "58030")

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
                self.aggregates(reader, replay)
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
                for offset in range(WINDOW - successful):
                    key = BASE_KEYS + 1 + offset
                    self.write(writer, f"INSERT INTO data (c0,c1,c2) VALUES ({key},1,{offset})", "INSERT 0 1")
                    replay.add(key, offset)
                full_high = len(replay.events) // 40
                one(reader, "SELECT crank_lsn()", "crank_lsn", [str(full_high)], "SELECT 1")
                first_seal = (self.store / "LIVE.WAL").read_bytes()
                with (self.store / "LIVE.WAL").open("rb") as pinned:
                    self.write(writer, "UPDATE data SET c2=502 WHERE c0=5 AND c1=3", "UPDATE 1")
                    self.assertEqual(pinned.read(), first_seal)
                replay.add(5, 502)
                self.assertEqual((self.store / "LIVE.S0").read_bytes(), first_seal)
                self.point(reader, replay, 5)
                for offset in range(1, WINDOW + 1):
                    key = BASE_KEYS + WINDOW + offset
                    self.write(writer, f"INSERT INTO data (c0,c1,c2) VALUES ({key},1,9)", "INSERT 0 1")
                    replay.add(key, 9)
                full_high = initial_high + WINDOW * 2 + 1
                one(reader, "SELECT crank_lsn()", "crank_lsn", [str(full_high)], "SELECT 1")
                self.assertTrue((self.store / "LIVE.S1").is_file())
                self.aggregates(reader, replay)
                self.assertEqual((self.store / "LIVE.S0").read_bytes(), first_seal)

        # Both sealed windows and the active window remain visible.
        with serve(compiler, service, self.root) as (peer, _):
            startup(peer)
            one(peer, "SELECT crank_lsn()", "crank_lsn", [str(full_high)], "SELECT 1")
            self.write(peer, "UPDATE data SET c2=500 WHERE c0=5 AND c1=1", "UPDATE 1")
            self.error(peer, "UPDATE data SET c2=499 WHERE c0=5 AND c1=1", "40001")
            one(peer, "SELECT crank_lsn()", "crank_lsn", [str(full_high)], "SELECT 1")
            for key in (1, 5, new_key, BASE_KEYS + WINDOW + 1, BASE_KEYS + WINDOW * 2):
                self.point(peer, replay, key)
            self.aggregates(peer, replay)
            self.assertEqual((self.store / "WINNERS").read_bytes(), winners)

    def image(self, windows):
        # Independent old-format and chained tail images over an empty CBW1.
        self.publish(Replay())
        self.initialize()
        base = WORD.unpack((self.store / "LIVE.BASE").read_bytes()[-8:])[0]
        prior = b""
        for slot in range(windows):
            high = (slot + 1) * WINDOW
            data = struct.pack("<5Q", 0x32574c43 if slot else 0x31574c43, base, high, high, WINDOW)
            data += prior + b"".join(ROW.pack(i, i, 1, 7, 1) for i in range(high - WINDOW + 1, high + 1))
            prior = WORD.pack(fnv64(data))
            name = "LIVE.WAL" if slot + 1 == windows else f"LIVE.S{slot:x}"
            (self.store / name).write_bytes(data + prior)
        return data + prior

    def test_full_chain_capacity_and_sealed_corruption(self):
        self.image(16)
        with serve(compiler, service, self.root) as (peer, _):
            startup(peer)
            self.error(peer, "UPDATE data SET c2=8 WHERE c0=1 AND c1=1", "53300")
            self.error(peer, "DELETE FROM data WHERE c0=1 AND c1=1", "53300")
            self.write(peer, "INSERT INTO data (c0,c1,c2) VALUES (1,1,7)", "INSERT 0 1")
            one(peer, "SELECT crank_lsn()", "crank_lsn", ["4096"], "SELECT 1")
            one(peer, "SELECT COUNT(*) FROM data", "count", ["4096"], "SELECT 1")
            one(peer, "SELECT SUM(c2) FROM data", "sum", ["28672"], "SELECT 1")
            one(peer, "SELECT c2 FROM data WHERE c0=4096", "c2", ["7"], "SELECT 1")

        seal = self.store / "LIVE.S5"
        original = seal.read_bytes()
        seal.unlink()
        self.fail_service()
        # A self-consistent substitution must fail the next link check.
        altered = bytearray(original[:-8])
        altered[48 + 24] ^= 1
        for bad in (b"", original[:-1], altered + original[-8:], altered + WORD.pack(fnv64(altered))):
            seal.write_bytes(bad)
            self.fail_service()
        seal.write_bytes(original)

        # A retry cannot use its cached ACK after losing a predecessor.
        children = []
        with self.assertRaisesRegex(RuntimeError, "^server exited with 3$"):
            with serve(compiler, service, self.root, on_start=children.append) as (peer, _):
                startup(peer)
                seal.unlink()
                with self.assertRaises(EOFError):
                    query(peer, "INSERT INTO data (c0,c1,c2) VALUES (1,1,7)")
                self.assertEqual(children[0].wait(timeout=10), 3)
        (self.store / "LIVE.BASE").unlink()
        (self.store / "LIVE.WAL").unlink()
        result = subprocess.run([initializer], cwd=self.root, capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 3)

    def test_cutover_crashes_and_rename_failures(self):
        self.cutover_faults("UPDATE data SET c2=8 WHERE c0=1 AND c1=1", "UPDATE 1", [["8"]])

    def test_delete_cutover_crashes_and_rename_failures(self):
        self.cutover_faults("DELETE FROM data WHERE c0=1 AND c1=1", "DELETE 1", [])

    def cutover_faults(self, statement, command, expected):
        head = self.image(1)
        active = self.store / "LIVE.WAL"
        sealed = self.store / "LIVE.S0"
        lookup = "SELECT c2 FROM data WHERE c0=1"
        for fault in ("VB", "VE", "VA", "LB", "LE", "LA"):
            with self.subTest(fault=fault):
                active.write_bytes(head)
                sealed.unlink(missing_ok=True)
                status = 3 if fault.endswith("E") else -9
                children = []
                with patch.dict(os.environ, CB_GENERATION_FAULT=fault):
                    with self.assertRaisesRegex(RuntimeError, f"^server exited with {status}$"):
                        with serve(compiler, gate, self.root, on_start=children.append,
                                   stderr=subprocess.PIPE) as (peer, _):
                            startup(peer)
                            with self.assertRaises(EOFError):
                                query(peer, statement)
                            self.assertEqual(children[0].wait(timeout=10), status)
                with children[0].stderr as stream:
                    self.assertEqual(stream.read(), fault.encode())
                # Only the operator can clear a dead writer's marker.
                if status == -9:
                    (self.store / "LIVE.WRITER").unlink()
                self.assertEqual(sealed.exists(), fault not in ("VB", "VE"))
                published = fault == "LA"
                self.assertEqual(active.read_bytes() != head, published)
                with serve(compiler, service, self.root) as (peer, _):
                    startup(peer)
                    one(peer, "SELECT crank_lsn()", "crank_lsn", [str(256 + published)], "SELECT 1")
                    self.assertEqual(rows(query(peer, lookup))[1], expected if published else [["7"]])
                    self.write(peer, statement, command)
                    self.write(peer, "INSERT INTO data (c0,c1,c2) VALUES (1,1,7)", "INSERT 0 1")
                    one(peer, "SELECT crank_lsn()", "crank_lsn", ["257"], "SELECT 1")
                    self.assertEqual(rows(query(peer, lookup))[1:], (expected, [f"SELECT {len(expected)}"]))
                self.assertEqual(sealed.read_bytes(), head)

    def compact(self, root, code=0, fault=None):
        directory = root / "store"
        before = {p.name: p.read_bytes() for p in directory.iterdir()}
        env = os.environ.copy()
        program = compactor
        if fault:
            env["CB_GENERATION_FAULT"] = fault
            program = compactor.with_name("gate")
        result = subprocess.run([program], cwd=root, env=env, capture_output=True, timeout=90)
        self.assertEqual(result.returncode, code, result.stderr[:240])
        if fault:
            self.assertEqual(result.stderr, fault.encode())
        if code == -9:
            # The subprocess was reaped above, so its stale marker can be cleared.
            (directory / "LIVE.WRITER").unlink()
        self.assertEqual({p.name: p.read_bytes() for p in directory.iterdir()}, before)
        return root / "rebased"

    def test_compact_full_capacity_advance_restart_and_retry_boundary(self):
        self.image(16)
        replay = Replay()
        for key in range(1, 4097):
            replay.add(key, 7)
        update = "UPDATE data SET c2=8 WHERE c0=1 AND c1=1"
        with serve(compiler, service, self.root) as (peer, _):
            startup(peer)
            self.error(peer, update, "53300")
            self.compact(self.root, 2)
        root = self.compact(self.root)
        store = root / "store"
        self.assertEqual((store / "WINNERS").read_bytes(), replay.snapshot())
        self.assertEqual(len((store / "LIVE.WAL").read_bytes()), 48)
        self.assertEqual(sorted(p.name for p in store.iterdir()), ["LIVE.BASE", "LIVE.WAL", "WINNERS"])
        with serve(compiler, service, root) as (peer, _):
            startup(peer)
            self.aggregates(peer, replay)
            self.error(peer, "INSERT INTO data (c0,c1,c2) VALUES (1,1,7)", "40001")
            self.write(peer, update, "UPDATE 1")
            replay.add(1, 8)
            self.write(peer, "INSERT INTO data (c0,c1,c2) VALUES (4097,1,7)", "INSERT 0 1")
            replay.add(4097, 7)
        # Re-running from the old root cannot clobber a newer store.
        self.compact(self.root, 3)
        with serve(compiler, service, root) as (peer, _):
            startup(peer)
            self.write(peer, update, "UPDATE 1")
            one(peer, "SELECT crank_lsn()", "crank_lsn", ["4098"], "SELECT 1")
            self.aggregates(peer, replay)
        latest = self.compact(root)
        self.assertEqual((latest / "store" / "WINNERS").read_bytes(), replay.snapshot())
        with serve(compiler, service, latest) as (peer, _):
            startup(peer)
            self.error(peer, update, "40001")
            self.aggregates(peer, replay)

    def test_compact_preserves_tombstones_nulls_and_history_checksum(self):
        replay = Replay()
        for key in range(8190):
            replay.add(key, key)
        replay.add(0, state=DELETED)
        replay.add(1, state=NULL)
        self.publish(replay)
        self.initialize()
        with serve(compiler, service, self.root) as (peer, _):
            startup(peer)
            for key, value in ((4097, 31), (2, 32), (2, 33), (4097, 34)):
                version = replay.latest[key][2]
                self.write(peer, f"UPDATE data SET c2={value} WHERE c0={key} AND c1={version}", "UPDATE 1")
                replay.add(key, value)
        root = self.compact(self.root)
        self.assertEqual((root / "store" / "WINNERS").read_bytes(), replay.snapshot())
        with serve(compiler, service, root) as (peer, _):
            startup(peer)
            self.aggregates(peer, replay)
            for key in (0, 1, 2, 4097):
                self.point(peer, replay, key)
            self.error(peer, "INSERT INTO data (c0,c1,c2) VALUES (0,1,1)", "40001")
            self.error(peer, "UPDATE data SET c2=32 WHERE c0=2 AND c1=1", "40001")

    def test_compact_rejects_bad_prefix_and_interrupted_publication(self):
        self.image(2)
        path = self.store / "LIVE.S0"
        original = path.read_bytes()
        path.write_bytes(original[:-1])
        self.assertFalse(self.compact(self.root, 3).exists())
        path.write_bytes(original)
        for fault in ("LE", "DB", "DE", "DA"):
            with self.subTest(fault=fault):
                root = self.compact(self.root, 3 if fault.endswith("E") else -9, fault)
                self.assertEqual((root / "store").exists(), fault == "DA")
                if fault == "DA":
                    with serve(compiler, service, root) as (peer, _):
                        startup(peer)
                        one(peer, "SELECT crank_lsn()", "crank_lsn", ["512"], "SELECT 1")
                        one(peer, "SELECT COUNT(*) FROM data", "count", ["512"], "SELECT 1")
                root.rename(self.root / f"interrupted-{fault}")
        with serve(compiler, service, self.root) as (peer, _):
            startup(peer)
            one(peer, "SELECT crank_lsn()", "crank_lsn", ["512"], "SELECT 1")

    def tool(self, binary, code=0, fault=None, root=None):
        root = root or self.root
        env = os.environ.copy()
        if fault:
            env["CB_GENERATION_FAULT"] = fault
            binary = binary.with_name("gate")
        result = subprocess.run([binary], cwd=root, env=env, capture_output=True, timeout=60)
        self.assertEqual(result.returncode, code, result.stderr[:240])
        if fault:
            self.assertEqual(result.stderr, fault.encode())
        if code == -9:
            (root / "store" / "LIVE.WRITER").unlink()

    def test_prepare_during_sql_then_catch_up_and_retire(self):
        replay = Replay()
        for key in range(4097):
            replay.add(key, key)
        replay.add(0, state=DELETED)
        replay.add(1, state=NULL)
        self.publish(replay)
        self.initialize()
        first = "UPDATE data SET c2=70 WHERE c0=2 AND c1=1"
        second = "UPDATE data SET c2=71 WHERE c0=2 AND c1=2"
        with serve(compiler, service, self.root) as (writer, _):
            startup(writer)
            self.write(writer, first, "UPDATE 1")
            replay.add(2, 70)
            pinned = replay.snapshot()
            # Hold the preparer before it binds the copied snapshot.
            env = dict(os.environ, CB_GENERATION_FAULT="AP")
            with subprocess.Popen([prepare.with_name("gate")], cwd=self.root, env=env,
                                  stderr=subprocess.PIPE) as child:
                try:
                    wait_stopped(child)
                    self.write(writer, second, "UPDATE 1")
                    replay.add(2, 71)
                    for key in range(4097, 4353):
                        self.write(writer, f"INSERT INTO data (c0,c1,c2) VALUES ({key},1,2)", "INSERT 0 1")
                        replay.add(key, 2)
                finally:
                    child.send_signal(signal.SIGCONT)
                self.assertEqual(child.wait(timeout=60), 0)
                self.assertEqual(child.stderr.read(), b"AP")
            self.tool(finalize, 2)
            self.write(writer, "UPDATE data SET c2=72 WHERE c0=2 AND c1=3", "UPDATE 1")
            replay.add(2, 72)
            self.aggregates(writer, replay)
        before = {p.name: p.read_bytes() for p in self.store.iterdir()}
        self.tool(finalize)
        self.assertEqual({p.name: p.read_bytes() for p in self.store.iterdir()}, before)
        self.fail_service(4)
        successor = self.root / "online"
        self.assertEqual((successor / "store" / "WINNERS").read_bytes(), pinned)
        with serve(compiler, service, successor) as (peer, _):
            startup(peer)
            self.error(peer, first, "40001")
            self.write(peer, second, "UPDATE 1")
            self.aggregates(peer, replay)
            self.write(peer, "UPDATE data SET c2=73 WHERE c0=2 AND c1=4", "UPDATE 1")
            replay.add(2, 73)
            wal = successor / "store" / "LIVE.WAL"
            current = wal.read_bytes()
            self.tool(finalize)
            self.assertEqual(wal.read_bytes(), current)
        with serve(compiler, service, successor) as (peer, _):
            startup(peer)
            self.aggregates(peer, replay)
            self.point(peer, replay, 2)
            self.write(peer, second, "UPDATE 1")
            one(peer, "SELECT crank_lsn()", "crank_lsn", [str(len(replay.events) // ROW.size)], "SELECT 1")

    def test_finalize_rejects_diverged_prefix_missing_marker_and_existing_target(self):
        head = self.image(1)
        self.tool(prepare)
        directory = self.root / "online"
        marker = directory / "PREPARED"
        original = marker.read_bytes()
        marker.unlink()
        self.tool(finalize, 3)
        marker.write_bytes(original)
        # Recompute the local checksum on a different valid source history.
        changed = bytearray(head[:-8])
        changed[40 + 24] ^= 1
        wal = self.store / "LIVE.WAL"
        wal.write_bytes(changed + WORD.pack(fnv64(changed)))
        self.tool(finalize, 3)
        wal.write_bytes(head)
        target = directory / "store"
        target.mkdir()
        inode = target.stat().st_ino
        self.tool(finalize, 3)
        self.assertEqual(target.stat().st_ino, inode)
        self.assertFalse((self.root / "LIVE.CUTOVER").exists())
        target.rmdir()
        self.tool(finalize)
        (self.root / "LIVE.CUTOVER").unlink()
        self.fail_service(4)
        self.tool(finalize, 3)

    def test_finalize_rejects_rewritten_superseded_catchup(self):
        self.image(1)
        self.tool(prepare)
        with serve(compiler, service, self.root) as (peer, _):
            startup(peer)
            self.write(peer, "UPDATE data SET c2=8 WHERE c0=1 AND c1=1", "UPDATE 1")
            self.write(peer, "UPDATE data SET c2=9 WHERE c0=1 AND c1=2", "UPDATE 1")
        self.tool(finalize, 3, "HE")
        staged = self.root / "online" / "pending" / "LIVE.WAL"
        original = staged.read_bytes()
        changed = bytearray(original[:-8])
        # Preserve the latest row, LSN and live count while changing
        # only a superseded value and its local checksum.
        changed[40 + 24] ^= 1
        staged.write_bytes(changed + WORD.pack(fnv64(changed)))
        self.tool(finalize, 3)
        self.assertFalse((self.root / "LIVE.CUTOVER").exists())
        self.assertFalse((self.root / "online" / "store").exists())
        staged.write_bytes(original)
        self.tool(finalize)

    def test_finalize_crash_before_and_after_retirement_and_rename(self):
        self.image(1)
        update = "UPDATE data SET c2=8 WHERE c0=1 AND c1=1"
        for fault in ("LA", "HE", "HA", "DB", "DE", "DA", "YE"):
            with self.subTest(fault=fault), TemporaryDirectory(dir=self.root) as tmp:
                root = Path(tmp)
                shutil.copytree(self.store, root / "store")
                self.tool(prepare, root=root)
                with serve(compiler, service, root) as (peer, _):
                    startup(peer)
                    self.write(peer, update, "UPDATE 1")
                self.tool(finalize, 3 if fault.endswith("E") else -9, fault, root)
                retired = fault not in ("LA", "HE")
                self.assertEqual((root / "LIVE.CUTOVER").exists(), retired)
                self.assertEqual((root / "online" / "store").exists(), fault in ("DA", "YE"))
                if retired:
                    with self.assertRaisesRegex(RuntimeError, "^server exited with 4$"):
                        with serve(compiler, service, root) as (peer, _):
                            startup(peer)
                            self.fail("retired source served a query")
                else:
                    with serve(compiler, service, root) as (peer, _):
                        startup(peer)
                        self.write(peer, "UPDATE data SET c2=9 WHERE c0=1 AND c1=2", "UPDATE 1")
                self.tool(finalize, root=root)
                with serve(compiler, service, root / "online") as (peer, _):
                    startup(peer)
                    self.write(peer, update, "UPDATE 1")
                    one(peer, "SELECT crank_lsn()", "crank_lsn", ["257" if retired else "258"], "SELECT 1")
                    one(peer, "SELECT c2 FROM data WHERE c0=1", "c2", ["8" if retired else "9"], "SELECT 1")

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
    from test_generations import wait_stopped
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
    compactor = out / "live_runs_compact" / "program"
    prepare = out / "live_runs_prepare" / "program"
    finalize = out / "live_runs_finalize" / "program"
    gate = service.with_name("gate")
    native_main(argv=[__file__])
