# SPDX-License-Identifier: Apache-2.0
"""Check grouped WINNERS reads using independent latest-row and decimal arithmetic."""

import argparse
from decimal import Decimal, ROUND_HALF_UP, localcontext
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

from test_pg_current import decode_error, one, query, rows, startup
from test_winner_runs import DELETED, NULL, Replay, ROW

MAX = (1 << 63) - 1
BIGINT = (0, 0, 20, 8, -1, 0)
NUMERIC = (0, 0, 1700, -1, -1, 0)


def expected_rows(replay, group, function, argument):
    groups = {}
    for key, _, version, value, state in replay.latest.values():
        if key > MAX or state == DELETED:
            continue
        row = (key, version, None if state == NULL else value)
        groups.setdefault(row[group], []).append(row[argument])
    output = []
    for key in sorted(groups, key=lambda x: (x is None, x)):
        values = [value for value in groups[key] if value is not None]
        if function == "count":
            result = str(len(groups[key]))
        elif not values:
            result = None
        elif function == "sum":
            result = str(sum(values))
        else:
            with localcontext() as context:
                context.prec = 64
                context.rounding = ROUND_HALF_UP
                result = f"{Decimal(sum(values)) / len(values):.16f}"
        output.append([str(key) if key is not None else None, result])
    return output


def check_group(case, peer, replay, group, function, argument=2):
    expression = "*" if function == "count" else f"c{argument}"
    high = len(replay.events) // ROW.size
    statement = (f"SELECT c{group}, {function}({expression}) FROM data "
                 f"GROUP BY c{group} AT LEAST LSN {high};")
    actual = rows(query(peer, statement))
    values = expected_rows(replay, group, function, argument)
    field = NUMERIC if function == "avg" else BIGINT
    description = [(f"c{group}", *BIGINT), (function, *field)]
    case.assertEqual(actual, ([description], values, [f"SELECT {len(values)}"]), statement)


@unittest.skipUnless(__name__ == "__main__", "needs native WINNERS pgwire listeners")
class RunGroups(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix="cb-pg-run-groups-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        store = self.root / "store"
        store.mkdir()
        self.winners = store / "WINNERS"

    def initialize(self, replay):
        self.winners.write_bytes(replay.snapshot())
        subprocess.run([initializer], cwd=self.root, check=True, timeout=30)

    def error(self, peer, statement, code):
        messages = query(peer, statement)
        self.assertEqual([tag for tag, _ in messages], [b"E", b"Z"], statement)
        self.assertEqual(decode_error(messages[0][1])["C"], code, statement)

    def verify(self, peer, replay):
        for function in ("sum", "count", "avg"):
            check_group(self, peer, replay, 1, function)
            check_group(self, peer, replay, 2, function)
        check_group(self, peer, replay, 2, "avg", 0)

    def test_visibility_null_groups_replacement_and_restart(self):
        replay = Replay()
        for key, value in enumerate((0, 1, 1, 9, 9, 7)):
            replay.add(key, value)
        replay.add(4, state=NULL)
        replay.add(5, state=DELETED)
        replay.add(6, state=NULL)
        replay.add(MAX + 1, MAX + 1)
        self.initialize(replay)
        with serve(compiler, immutable, self.root) as (peer, _):
            startup(peer)
            self.verify(peer, replay)
        with serve(compiler, writer, self.root) as (primary, _), serve(compiler, reader, self.root) as (replica, _):
            startup(primary)
            startup(replica)
            self.verify(replica, replay)
            for sql, key, value, command in (
                ("UPDATE data SET c2=8 WHERE c0=4 AND c1=2", 4, 8, "UPDATE 1"),
                ("UPDATE data SET c2=9 WHERE c0=4 AND c1=3", 4, 9, "UPDATE 1"),
                ("INSERT INTO data (c0,c1,c2) VALUES (7,1,7)", 7, 7, "INSERT 0 1"),
            ):
                one(primary, sql, None, None, command)
                replay.add(key, value)
            self.verify(primary, replay)
            self.verify(replica, replay)
        for listener in (reader, writer):
            with serve(compiler, listener, self.root) as (peer, _):
                startup(peer)
                self.verify(peer, replay)

    def test_grouped_delete_fences_shared_visible_and_durable_readers(self):
        replay = Replay()
        replay.add(1, 10)
        replay.add(2, 10)
        replay.add(3, state=NULL)
        replay.add(4, 20)
        self.initialize(replay)

        # Remove one contributor, a NULL group, and a superseding live
        # version. The original immutable value must never reappear.
        with serve(compiler, durable_writer, self.root) as (primary, _):
            startup(primary)
            with connect(primary) as shared, \
                    serve(compiler, reader, self.root) as (visible, _), \
                    serve(compiler, durable_reader, self.root) as (safe, _):
                for peer in (shared, visible, safe):
                    startup(peer)
                    self.verify(peer, replay)
                one(primary, "UPDATE data SET c2=30 WHERE c0=4 AND c1=1", None, None, "UPDATE 1")
                replay.add(4, 30)
                for key, version in ((1, 1), (3, 1), (4, 2)):
                    statement = f"DELETE FROM data WHERE c0={key} AND c1={version}"
                    one(primary, statement, None, None, "DELETE 1")
                    replay.add(key, state=DELETED)
                    for peer in (shared, visible, safe):
                        self.verify(peer, replay)
        # Reopen the readers before the writer can repair a missing mark.
        for listener in (reader, durable_reader, durable_writer):
            with serve(compiler, listener, self.root) as (peer, _):
                startup(peer)
                if listener == durable_writer:
                    one(peer, statement, None, None, "DELETE 1")
                one(peer, "SELECT crank_lsn()", "crank_lsn", ["8"], "SELECT 1")
                self.verify(peer, replay)

    def test_grouped_delete_respects_unadvanced_durable_watermark(self):
        replay = Replay()
        replay.add(1, 4)
        replay.add(2, 9)
        self.initialize(replay)
        with serve(compiler, durable_writer, self.root) as (primary, _):
            startup(primary)
        # Ordinary commits advance visibility but leave LIVE.DURABLE alone.
        with serve(compiler, writer, self.root) as (primary, _), \
                serve(compiler, durable_reader, self.root) as (safe, _), \
                serve(compiler, reader, self.root) as (visible, _):
            for peer in (primary, safe, visible):
                startup(peer)
            one(primary, "DELETE FROM data WHERE c0=2 AND c1=1", None, None, "DELETE 1")
            self.verify(safe, replay)
            self.error(safe, "SELECT c1,avg(c2) FROM data GROUP BY c1 AT LEAST LSN 3", "40001")
            replay.add(2, state=DELETED)
            self.verify(visible, replay)
        with serve(compiler, durable_writer, self.root) as (primary, _):
            startup(primary)
            with serve(compiler, durable_reader, self.root) as (safe, _):
                startup(safe)
                self.verify(safe, replay)

    def test_empty_denied_and_future(self):
        replay = Replay()
        self.initialize(replay)
        with serve(compiler, writer, self.root) as (peer, _):
            startup(peer)
            self.verify(peer, replay)
            self.error(peer, "SELECT c3,count(*) FROM data GROUP BY c3 AT LEAST LSN 1", "42501")
            self.error(peer, "SELECT c1,avg(c3) FROM data GROUP BY c1 AT LEAST LSN 1", "42501")
            self.error(peer, "SELECT c1,sum(c2) FROM data GROUP BY c1 AT LEAST LSN 1", "40001")

    def test_large_average_overflow_and_checked_pages(self):
        replay = Replay()
        for key in range(9001):
            replay.add(key, MAX - (key % 3))
        replay.add(1, state=NULL)
        replay.add(2, state=DELETED)
        self.initialize(replay)
        with serve(compiler, writer, self.root) as (peer, _):
            startup(peer)
            self.error(peer, "SELECT c1,sum(c2) FROM data GROUP BY c1", "22003")
            check_group(self, peer, replay, 1, "avg")
            check_group(self, peer, replay, 1, "count")
            with self.winners.open("r+b") as file:
                file.seek(8500 * ROW.size)
                file.write(b"BAD")
            self.error(peer, "SELECT c1,sum(c3) FROM data GROUP BY c1", "42501")
            self.error(peer, "SELECT c1,avg(c2) FROM data GROUP BY c1", "58030")

    def test_group_capacity_includes_null_and_errors_are_atomic(self):
        replay = Replay()
        for key in range(127):
            replay.add(key, MAX - key)
        replay.add(127, state=NULL)
        self.initialize(replay)
        with serve(compiler, writer, self.root) as (peer, _):
            startup(peer)
            check_group(self, peer, replay, 2, "avg")
            one(peer, "INSERT INTO data (c0,c1,c2) VALUES (128,1,0)", None, None, "INSERT 0 1")
            replay.add(128, 0)
            self.error(peer, "SELECT c2,count(*) FROM data GROUP BY c2", "54000")
            check_group(self, peer, replay, 1, "avg")

    def test_bigint_input_is_checked_before_null_sentinel(self):
        replay = Replay()
        replay.add(0, (1 << 64) - 1)
        self.initialize(replay)
        with serve(compiler, writer, self.root) as (peer, _):
            startup(peer)
            self.error(peer, "SELECT c2,count(*) FROM data GROUP BY c2", "22003")
            self.error(peer, "SELECT c1,avg(c2) FROM data GROUP BY c1", "22003")
            check_group(self, peer, replay, 1, "count")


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
    durable_writer = out / "pg_durable_runs/program"
    durable_reader = out / "pg_durable_reader/program"
    reader = out / "pg_live_reader/program"
    writer = out / "pg_live_runs/program"
    immutable = out / "pg_runs/program"
    initializer = out / "live_runs_init/program"
    native_main(argv=[__file__])
