# SPDX-License-Identifier: Apache-2.0
"""Replay synthetic grouped-scan receipts without running timing trials."""

from copy import deepcopy
import struct
import unittest

import parallel_groups as pg


def sample():
    fixture = deepcopy(pg.model())
    names = ("first", "second", "third", "fourth")
    tasks = [dict(task=name, beside=[n for n in names if n != name], runs="pool") for name in names]
    builds = {str(n): dict(compile=["clang", "-O3", "-pthread", f"-DUNI_THREADS={n}"],
                           clang={"version": "test"}, bytes=200, sha256=str(n) * 64)
              for n in pg.THREADS}
    trials = [[dict(threads=n, pages=fixture["pages"], rows=fixture["rows"], load_ns=100,
                    scan_ns=200 if n == 1 else 100, wall_ns=320, peak_rss_kib=3400,
                    result_sha256=fixture["result_sha256"]) for n in pg.order(i)]
              for i in range(pg.PAIRS)]
    return dict(schema=1, host=dict(cpu="test", platform="Linux", affinity=[0, 1]),
                tasks=tasks, fixture=fixture, builds=builds, trials=trials)


class ParallelGroups(unittest.TestCase):
    def test_strict_filter_and_partial_pages(self):
        parts = [[(0, 17, 7)], [(64, 1, 9), (255, 17, 10)], [(1024, 1, 13)]]
        self.assertEqual(pg.shape(parts), (3, 4))
        answers = list(struct.iter_unpack("<QQ", pg.oracle(parts)))
        self.assertEqual(answers[1::16], [(0, 0), (1, 7), (3, 26), (3, 26)])
        self.assertEqual(sum(pair != (0, 0) for pair in answers), 3)
        self.assertEqual(pg.shape(pg.batches()), (258, 65537))

    def test_balanced_pairs_and_rendering(self):
        data = sample()
        text = pg.render(data)
        self.assertIn("2.000×", text)
        self.assertIn("6/6 pairs", text)
        self.assertEqual([pair[0]["threads"] for pair in data["trials"]], [1, 4, 1, 4, 1, 4])

    def test_rejects_bad_participation_order_and_fixture(self):
        for change in (
            lambda d: d["tasks"][1].update(runs="caller"),
            lambda d: d["tasks"][2]["beside"].pop(),
            lambda d: d["builds"]["4"]["compile"].append("-DUNI_THREADS=1"),
            lambda d: d["builds"]["4"].update(sha256="1" * 64),
            lambda d: d["builds"]["1"].update(sha256="short"),
            lambda d: d["trials"].pop(),
            lambda d: d["trials"][1].reverse(),
            lambda d: d["fixture"].update(pages=257),
            lambda d: d["fixture"]["files"].update(MANIFEST="1" * 64),
            lambda d: d["fixture"].update(result_sha256="1" * 64),
        ):
            data = sample()
            change(data)
            with self.assertRaises(ValueError):
                pg.render(data)

    def test_rejects_impossible_stage_times_and_incorrect_answers(self):
        for key, value in (("scan_ns", True), ("wall_ns", 20), ("load_ns", -1),
                           ("peak_rss_kib", 0), ("rows", 65536), ("pages", 257),
                           ("threads", 2), ("result_sha256", "a" * 64)):
            data = sample()
            data["trials"][-1][-1][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                pg.render(data)
