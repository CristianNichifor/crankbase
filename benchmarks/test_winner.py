# SPDX-License-Identifier: Apache-2.0
"""Check two-run visibility against commit-order replay of the retained history."""

import argparse
from collections import Counter
from pathlib import Path
import random
import struct
import subprocess
import unittest


MAX = 2**64 - 1
ROW = struct.Struct("<5Q")
GROUP = struct.Struct("<3Q")
HEADER = struct.Struct("<10Q")
POINT, PROJECT, GROUPED = range(3)
ALL, MINIMUM, IS_NULL = range(3)
VALUE, NULL, DELETE = 1, 2, 3


def request(cold, hot, high, mode, key=0, predicate=ALL, minimum=0,
            mask=7, first=0, limit=MAX):
    header = HEADER.pack(len(cold), len(hot), high, mode, key, predicate,
                         minimum, mask, first, limit)
    return header + b"".join(ROW.pack(*row) for row in cold + hot)


def execute(data):
    return subprocess.run([tool], input=data, capture_output=True, timeout=10)


def history(mutations):
    versions = Counter()
    for lsn, (key, state, value) in enumerate(mutations, 1):
        versions[key] += 1
        yield key, lsn, versions[key], value, state


def model(rows, high, mode, key, predicate, minimum, first, limit):
    current = {}
    for row in rows[:high]:
        if row[4] == DELETE:
            current.pop(row[0], None)
        else:
            current[row[0]] = row
    result = []
    for k in sorted(current):
        if not first <= k < limit or (mode == POINT and k != key):
            continue
        row = current[k]
        if predicate == IS_NULL and row[4] != NULL:
            continue
        if predicate == MINIMUM and (row[4] == NULL or row[3] < minimum):
            continue
        result.append(row)
    if mode == GROUPED:
        groups = Counter((row[4], row[3]) for row in result)
        return sorted((*pair, count) for pair, count in groups.items())
    return result


@unittest.skipUnless(__name__ == "__main__", "needs native winner_tool binary")
class Winner(unittest.TestCase):
    def compare(self, rows, cold, hot, high, key, predicate=ALL, minimum=0,
                first=0, limit=MAX):
        for mode in (POINT, PROJECT, GROUPED):
            with self.subTest(high=high, mode=mode, key=key, predicate=predicate):
                data = request(sorted(cold), sorted(hot), high, mode, key,
                               predicate, minimum, 4 if mode == GROUPED else 7,
                               first, limit)
                result = execute(data)
                self.assertEqual(result.returncode, 0, result.stderr[:240])
                if mode == GROUPED:
                    actual = sorted(GROUP.iter_unpack(result.stdout))
                else:
                    actual = list(ROW.iter_unpack(result.stdout))
                self.assertEqual(actual, model(rows, high, mode, key, predicate,
                                               minimum, first, limit))

    def test_move_delete_reinsert_null_zero_and_duplicate_copy(self):
        rows = list(history([(7, VALUE, 90), (42, VALUE, 0), (7, VALUE, 1),
                             (42, NULL, 0), (7, DELETE, 0), (7, VALUE, MAX)]))
        for high in range(len(rows) + 1):
            for predicate, minimum in ((ALL, 0), (MINIMUM, 50), (IS_NULL, 0)):
                self.compare(rows, rows[:3], rows[2:], high, 7, predicate, minimum)
        self.compare(rows, rows, [], 4, 42, MINIMUM, 0)
        self.compare([], [], [], 0, 0)

    def test_random_prefixes_and_interleaved_sources(self):
        rng = random.Random(2179)
        keys = [0, 1, 42, MAX - 1] + rng.sample(range(100, 1_000_000), 32)
        mutations = []
        for _ in range(500):
            state = rng.choice([VALUE, VALUE, VALUE, DELETE, NULL])
            mutations.append((rng.choice(keys), state, rng.randrange(12) if state == VALUE else 0))
        rows = list(history(mutations))
        for _ in range(40):
            cold, hot = [], []
            for row in rows:
                rng.choice((cold, hot)).append(row)
            self.compare(rows, cold, hot, rng.randrange(501), rng.choice(keys),
                         rng.randrange(3), rng.randrange(12), rng.choice([0, 42]),
                         rng.choice([MAX, 500_000]))

    def test_capacity(self):
        rows = list(history((i, VALUE, i % 128) for i in range(8192)))
        self.compare(rows, rows[:4096], rows[4096:], len(rows), 8191)

    def test_grants_precede_input_and_predicates(self):
        row = (1, 1, 1, 7, VALUE)
        for mode in (POINT, PROJECT, GROUPED):
            for mask in ([0, 3] if mode == GROUPED else [0, 3, 5, 6]):
                for rows in ([], [row]):
                    data = request(rows, [], 1, mode, 1, MINIMUM, 8, mask)
                    denied = execute(data[:HEADER.size])
                    self.assertEqual((denied.returncode, denied.stdout), (2, b""))
        self.compare([row], [], [row], 1, 1, first=2)

    def test_invalid_runs_never_emit_partial_results(self):
        row = (1, 1, 1, 7, VALUE)
        valid = request([row], [], 1, PROJECT)
        cases = [valid[:-1], valid + b"x", request([row, (0, 2, 1, 7, VALUE)], [], 2, PROJECT)]
        for bad in [(1, 1, 1, 8, VALUE), (1, 2, 1, 0, DELETE),
                    (2, 0, 1, 0, VALUE), (2, 2, 0, 0, VALUE),
                    (2, 2, 3, 0, VALUE), (2, 2, 1, 1, NULL),
                    (2, 2, 1, 0, 4), (2, 2, 1, 0, 0)]:
            cases.append(request([row], [bad], 2, PROJECT))
        cases.append(request(list(history((i, VALUE, i) for i in range(129))),
                             [], 129, GROUPED))
        for data in cases:
            result = execute(data)
            self.assertIn(result.returncode, (1, 3))
            self.assertEqual(result.stdout, b"")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    tool = args.out.resolve() / "winner_tool/program"
    from unit_report import native_main
    native_main(argv=[__file__])
