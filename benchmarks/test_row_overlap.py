# SPDX-License-Identifier: Apache-2.0
"""Replay Row publication races and reject fabricated visibility or timing."""

import copy
import unittest

import row_overlap as overlap
from test_row import expected_output, make_batches
from writers import row_store


def fixture():
    batches = overlap.history()
    pairs = []
    for end in range(8, 129, 4):
        # The reader sometimes opens the previous manifest, sometimes the new one.
        head = end if end % 8 else end - 4
        seq = 1 if end % 8 == 0 else end - 4
        pairs.append({"write": {"start_ns": end + 1, "end_ns": end + 3, "ack": end},
                      "read": {"start_ns": end, "end_ns": end + 2, "snapshot": seq,
                               "output": expected_output(batches[:head], 7, seq).decode()}})
    return {"first": {"start_ns": 1, "end_ns": 4, "ack": 4}, "pairs": pairs,
            "store": row_store(make_batches(batches)),
            "reopened": [expected_output(batches, 7, seq).decode() for seq in (1, 127, 128)]}


class RowOverlap(unittest.TestCase):
    def setUp(self):
        self.data = fixture()

    def test_complete_heads_and_actual_overlap(self):
        self.assertIn("16 prior and 15 newly published", overlap.render(self.data))
        self.data["pairs"][0]["write"]["start_ns"] = 10
        self.assertIn("30 of 31", overlap.render(self.data))

    def test_incomplete_or_impossible_read(self):
        for change in ({"output": "6\n6\n1\n7\n"}, {"output": "4\n4\n1\n28\n"},
                       {"snapshot": True}, {"end_ns": 8},
                       {"output": "8\n8\n1\n7\n", "end_ns": 9}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                data = copy.deepcopy(self.data)
                data["pairs"][0]["read"].update(change)
                overlap.render(data)

    def test_wrong_ack_or_order(self):
        for change in ({"ack": 7}, {"start_ns": 7}, {"end_ns": 9}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                data = copy.deepcopy(self.data)
                data["pairs"][0]["write"].update(change)
                overlap.render(data)

    def test_missing_pairs_digests_or_final_answers(self):
        for name, value in (("pairs", self.data["pairs"][:-1]), ("store", {}),
                            ("reopened", []), ("first", {"start_ns": 4, "end_ns": 4, "ack": 4})):
            with self.subTest(name=name), self.assertRaises(ValueError):
                overlap.render({**self.data, name: value})
