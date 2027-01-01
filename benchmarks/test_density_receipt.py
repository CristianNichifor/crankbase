# SPDX-License-Identifier: Apache-2.0
"""Require exact density trial inputs, encodings and complete timings."""

import unittest
from unittest.mock import patch

import density


class DensityReceipt(unittest.TestCase):
    def setUp(self):
        output = "".join(f"{i} 256 320 400\n" for i in range(8))
        with patch.object(density.subprocess, "check_output", return_value=output):
            self.data = density.collect("trial")

    def test_replay(self):
        text = density.render(self.data)
        self.assertIn("High baseline | 256 | frame | 2048 | 344", text)
        self.assertIn("Random 64-bit | 256 | plain | 2048 | 2064", text)

    def test_rejects_bad_shapes_and_measurements(self):
        case = self.data["cases"][0]
        for field, value in (("encoded_sha256", ""), ("encoded_bytes", 0), ("codec", "plain"),
                             ("rounds", case["rounds"][:-1]), ("rounds", case["rounds"][::-1]),
                             ("rounds", [[0, 256, -1, 1], *case["rounds"][1:]])):
            with self.subTest(field=field), patch.dict(case, {field: value}), self.assertRaises(ValueError):
                density.render(self.data)
        for field, value in (("cases", self.data["cases"][1:]), ("header_bytes", 0),
                             ("scratch_array_bytes", 1024)):
            with self.subTest(field=field), patch.dict(self.data, {field: value}), self.assertRaises(ValueError):
                density.render(self.data)
