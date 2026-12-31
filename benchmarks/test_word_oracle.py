# SPDX-License-Identifier: Apache-2.0
"""Seed-zero XXH64 fixtures checked against libxxhash independently."""

import unittest

if __package__:
    from .word_oracle import xxh64
else:
    from word_oracle import xxh64


class WordOracle(unittest.TestCase):
    def test_seed_zero_vectors(self):
        for data, expected in (
            (b"", 0xEF46DB3751D8E999),
            (b"a", 0xD24EC4F1A98C6E5B),
            (b"abc", 0x44BC2CF5AD770999),
            (b"123456789", 0x8CB841DB40E6AE83),
            (b"The quick brown fox jumps over the lazy dog", 0x0B242D361FDA71BC),
        ):
            with self.subTest(data=data):
                self.assertEqual(xxh64(data), expected)

    def test_little_endian_stripes_and_tails(self):
        data = bytes(range(256))
        for size, expected in (
            (4, 0xFFCED8604453CC1E),
            (7, 0x14CC643F630C72D2),
            (8, 0x884A173614B81B8D),
            (31, 0xC346D2B59B4D8EE1),
            (32, 0xCBF59C5116FF32B4),
            (33, 0x0C535D1ACAFB8EAD),
            (47, 0x0D9883A03E7BFBB8),
            (64, 0xF7C67301DB6713F0),
            (65, 0xC31EB63B2AE4465B),
            (256, 0x1FACBE8406CD904B),
        ):
            with self.subTest(size=size):
                self.assertEqual(xxh64(data[:size]), expected)
