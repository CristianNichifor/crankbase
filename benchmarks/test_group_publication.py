# SPDX-License-Identifier: Apache-2.0
"""Check SQL grouping on either side of journal export and reclamation."""

import argparse
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


@unittest.skipUnless(__name__ == "__main__", "requires the generation fixtures")
class GroupPublication(unittest.TestCase):
    def test_move_groups_while_exporter_holds_old_journal(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            store = root / "store"
            store.mkdir()
            winners = {}
            high = 0

            def check(reader):
                expected = {}
                for version, value in winners.values():
                    expected[value] = expected.get(value, 0) + version
                self.assertEqual(grouped(reader, "SELECT c2, SUM(c1) FROM data GROUP BY c2"),
                                 {"high": high, "groups": [list(x) for x in sorted(expected.items())]})

            def advance(writer, reader, key, value):
                nonlocal high
                version = winners.get(key, (0, 0))[0]
                if version:
                    sql = f"UPDATE data SET c2={value} WHERE c0={key} AND c1={version}"
                else:
                    sql = f"INSERT INTO data (c0,c1,c2) VALUES ({key},1,{value})"
                high += 1
                ack = mutate(writer, sql)
                self.assertEqual(ack, {"sequence": high, "high": high})
                winners[key] = (version + 1, value)
                check(reader)
                self.assertEqual(mutate(writer, sql), ack)
                check(reader)

            server = out / "query_server/program"
            with serve(compiler, server, root) as (writer, _), socket.create_connection(
                    writer.getpeername(), timeout=10) as reader:
                check(reader)
                for i in range(8):
                    advance(writer, reader, i % 4, i % 3)
                # Suspend before the first PAX header. The foreground can
                # publish new winners even while this export cannot finish.
                with subprocess.Popen([out / "export_generation/gate"], cwd=root,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                      env=dict(os.environ, CB_GENERATION_FAULT="WP")) as child:
                    try:
                        wait_stopped(child)
                        for i in range(8):
                            advance(writer, reader, i % 4, 10 + i % 2)
                        self.assertIsNone(child.poll())
                        child.send_signal(signal.SIGCONT)
                        self.assertEqual(child.communicate(timeout=30), (b"1\n", b"WP"))
                        self.assertEqual(child.returncode, 0)
                    finally:
                        if child.poll() is None:
                            child.kill()
                self.assertFalse((store / "j0000000000000001").exists())
                check(reader)
                self.assertEqual(subprocess.check_output([out / "export_generation/program"],
                                                         cwd=root, timeout=30), b"2\n")
                self.assertFalse((store / "j0000000000000002").exists())
                advance(writer, reader, 0, 99)
            with serve(compiler, server, root) as (reader, _):
                check(reader)


if __name__ == "__main__":
    from resident import serve
    from test_generations import wait_stopped
    from unit_report import native_main

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "clients"))
    from current_sql import grouped, mutate

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("generations", type=Path)
    args = parser.parse_args()
    compiler, out = args.compiler.resolve(), args.generations.resolve()
    native_main(argv=[__file__])
