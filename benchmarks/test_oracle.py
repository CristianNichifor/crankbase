# SPDX-License-Identifier: Apache-2.0
"""Cross-check the row model against fixed CrankScope results."""

import unittest

if __package__:
    from .oracle import VALID_ROWS, expected
else:
    from oracle import VALID_ROWS, expected


# Generated with crank-lang tools/bench/crankdb_oracle.py at
# 70307d3ef73463b34a3bc5c2e7c5908d40a5b1da (frequency-based model).
FIXTURES = {
    1: b"1\n1500\n1\n1\n1\n763050\n574656110\n",
    255: b"255\n1500\n1\n1\n74\n195609330\n42467014286\n",
    256: b"256\n1500\n1\n1\n75\n196378624\n43043029542\n",
    257: b"257\n1500\n1\n2\n75\n197141674\n43043029542\n",
    65_535: b"65535\n1500\n1\n256\n16384\n50281732850\n9402827816960\n",
    65_536: b"65536\n1500\n1\n256\n16384\n50282496000\n9402827816960\n",
    100_000_000: b"100000000\n1500\n1526\n390625\n25000011\n76724999962624\n14347582938233382\n",
    # The 1,024-row cycle divides 65,536. Scale every additive chunk field by 1,526.
    100_007_936: b"100007936\n1500\n1526\n390656\n25001984\n76731088896000\n14348715248680960\n",
    65_537: b"65537\n1500\n2\n257\n16385\n50283259050\n9403402473070\n",
}


class RowModelTest(unittest.TestCase):
    def test_exact_output(self):
        self.assertTrue(set(VALID_ROWS).issubset(FIXTURES))
        for rows, output in FIXTURES.items():
            with self.subTest(rows=rows):
                self.assertEqual(expected(rows), output)

    def test_invalid_counts(self):
        for rows in (0, -1, 100_000_001, True, 1.0, "1"):
            with self.subTest(rows=rows):
                with self.assertRaises(ValueError):
                    expected(rows)


if __name__ == "__main__":
    unittest.main()
