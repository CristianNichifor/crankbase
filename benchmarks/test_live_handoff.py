# SPDX-License-Identifier: Apache-2.0
"""Exercise the independent aggregate listener through a prepared cutover."""

from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from resident import serve
from test_pg_current import decode_error, one, query, startup
from test_winner_runs import Replay


def expect_error(peer, sql, code):
    messages = query(peer, sql)
    if [tag for tag, _ in messages] != [b"E", b"Z"] or decode_error(messages[0][1]).get("C") != code:
        raise AssertionError(f"expected {code} for {sql}, received {messages!r}")


def check_visible(peer, lsn, total):
    one(peer, "SELECT crank_lsn()", "crank_lsn", [str(lsn)], "SELECT 1")
    one(peer, f"SELECT SUM(c2) FROM data AT LEAST LSN {lsn}", "sum", [str(total)], "SELECT 1")


@unittest.skipUnless(__name__ == "__main__", "needs native checkpoint and pgwire programs")
class LiveHandoff(unittest.TestCase):
    def test_retired_reader_and_retry_boundary_across_successor_restart(self):
        def run(name, status=0):
            result = subprocess.run([build / name / "program"], cwd=root, capture_output=True, timeout=60)
            self.assertEqual(result.returncode, status, result.stderr[:240])

        with TemporaryDirectory() as work:
            root = Path(work)
            store = root / "store"
            store.mkdir()
            replay = Replay()
            replay.add(1, 10)
            replay.add(2, 20)
            initial = subprocess.check_output([build / "winner_index/program"], cwd=store,
                                              input=b"B" + replay.events, timeout=60)
            self.assertEqual(initial, replay.status())
            run("live_runs_init")
            server = build / "pg_live_runs/program"
            follower = build / "pg_live_reader/program"
            before = "UPDATE data SET c2=11 WHERE c0=1 AND c1=1"
            during = "UPDATE data SET c2=12 WHERE c0=1 AND c1=2"
            after = "UPDATE data SET c2=13 WHERE c0=1 AND c1=3"
            with serve(compiler, follower, root) as (original, _):
                startup(original)
                check_visible(original, 2, 30)
                with serve(compiler, server, root) as (writer, _):
                    startup(writer)
                    one(writer, before, None, None, "UPDATE 1")
                    run("live_runs_prepare")
                    check_visible(original, 3, 31)
                    run("live_runs_finalize", status=2)
                    one(writer, during, None, None, "UPDATE 1")
                    check_visible(original, 4, 32)
                run("live_runs_finalize")
                successor = root / "online"
                with serve(compiler, server, successor) as (writer, _), \
                     serve(compiler, follower, successor) as (reader, _):
                    startup(writer)
                    startup(reader)
                    check_visible(reader, 4, 32)
                    expect_error(writer, before, "40001")
                    one(writer, during, None, None, "UPDATE 1")
                    one(writer, after, None, None, "UPDATE 1")
                    check_visible(reader, 5, 33)
                    # No minimum LSN. A stale but plausible result must still fail.
                    for sql in ("SELECT crank_lsn()", "SELECT SUM(c2) FROM data",
                                "SELECT c2 FROM data WHERE c0=1"):
                        expect_error(original, sql, "58030")
            with serve(compiler, server, successor) as (writer, _):
                startup(writer)
                one(writer, during, None, None, "UPDATE 1")
                one(writer, after, None, None, "UPDATE 1")
                check_visible(writer, 5, 33)


if __name__ == "__main__":
    from unit_report import native_main
    compiler, build = (Path(arg).resolve() for arg in sys.argv[1:])
    native_main(argv=[__file__])
