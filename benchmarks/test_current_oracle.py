# SPDX-License-Identifier: Apache-2.0
"""Cross-check a live writer, its durable retries and SQL against an independent map."""

import argparse
from pathlib import Path
import random
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


@unittest.skipUnless(__name__ == "__main__", "needs native Hybrid generation fixtures")
class CurrentOracle(unittest.TestCase):
    def check_view(self, peer, state, high):
        rows = sorted(state.items())
        queries = {
            "SELECT c0 FROM data": [key for key, _ in rows],
            "SELECT c1 FROM data": [version for _, (version, _) in rows],
            "SELECT COUNT(*) FROM data": [len(rows)],
            "SELECT SUM(c1) FROM data": [sum(v for _, (v, _) in rows) if rows else None],
            "SELECT c0 FROM data WHERE c1 >= 2 LIMIT 2": [k for k, (v, _) in rows if v >= 2][:2],
            "SELECT c1499 FROM data WHERE c0 <> 2": [
                (k << 48) + (v << 16) + 1499 for k, (v, _) in rows if k != 2],
        }
        for sql, expected in queries.items():
            self.assertEqual(query(peer, sql), {"high": high, "values": expected}, sql)

    def test_seeded_visibility_across_journal_reclamation(self):
        randomizer = random.Random(20270101)
        state = {}
        high = 0
        with TemporaryDirectory() as work:
            root = Path(work)
            store = root / "store"
            store.mkdir()
            # Key 3 stays cold through all subsequent journal reclamations.
            for generation in range(1, 5):
                with serve(compiler, writer, root, stdout=subprocess.DEVNULL) as (peer, _):
                    self.check_view(peer, state, high)
                    for key, (version, seq) in sorted(state.items()):
                        peer.sendall(packet(key, version))
                        self.assertEqual(receive(peer), (seq, high))
                    if generation == 4:
                        break
                    for _ in range(SPAN):
                        key = high if high < 4 else randomizer.randrange(3)
                        version = state.get(key, (0, 0))[0] + 1
                        high += 1
                        peer.sendall(packet(key, version))
                        self.assertEqual(receive(peer), (high, high))
                        state[key] = (version, high)
                        self.check_view(peer, state, high)
                        if version > 1:
                            old = (key << 48) + ((version - 1) << 16) + 2
                            self.assertEqual(query(peer, f"SELECT c0 FROM data WHERE c2 = {old}"),
                                             {"high": high, "values": []})
                    published = subprocess.check_output([exporter], cwd=root, timeout=30)
                    self.assertEqual(published, f"{generation}\n".encode())
                    self.assertFalse((store / f"j{generation:016x}").exists())
                    self.check_view(peer, state, high)


if __name__ == "__main__":
    from resident import serve
    from test_generations import SPAN
    from test_row_server import receive
    from test_updates import packet
    from unit_report import native_main

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "clients"))
    from current_sql import query

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("generations", type=Path)
    args = parser.parse_args()
    compiler, out = args.compiler.resolve(), args.generations.resolve()
    writer = out / "query_server/program"
    exporter = out / "export_generation/program"
    native_main(argv=[__file__])
