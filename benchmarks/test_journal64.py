# SPDX-License-Identifier: Apache-2.0
"""Check CBJ2 groups, crash boundaries and strict separation from CBJ1."""

import argparse
from pathlib import Path
import struct
import unittest

if __package__:
    from . import test_journal as legacy, test_journal_trial as trial
    from .test_updates import packet
    from .word_oracle import xxh64
else:
    import test_journal as legacy
    import test_journal_trial as trial
    from test_updates import packet
    from word_oracle import xxh64


def header(first, count):
    span = struct.pack("<QQ", first, count)
    return struct.pack("<4sI", b"CBJ2", legacy.crc32c(span)) + span


def group(first, records):
    body = header(first, len(records)) + b"".join(records)
    return body + struct.pack("<4sQQ", b"END2", xxh64(body), first + len(records) - 1)


@unittest.skipUnless(__name__ == "__main__", "needs native CBJ1 and CBJ2 recovery")
class Journal64(legacy.RecoveryCases, unittest.TestCase):
    group = staticmethod(group)
    header = staticmethod(header)
    footer_size = 20

    def test_scanners_reject_foreign_groups_and_mixed_histories(self):
        old = legacy.group(1, [packet(0, 1, 1)])
        old_next = legacy.group(2, [packet(0, 2, 2)])
        for scanner, good, foreign, foreign_next in (
                (self.recover, self.first, old, old_next),
                (self.legacy_recover, old, self.first, self.second)):
            # An intact header determines the format even if the body is torn.
            for data in (foreign, foreign[:24], good + foreign_next, good + foreign_next[:24]):
                with self.subTest(scanner=scanner, size=len(data)):
                    self.check(data, scanner=scanner)


@unittest.skipUnless(__name__ == "__main__", "needs native CBJ2 writer and recovery")
class Journal64Trial(trial.TrialCases, unittest.TestCase):
    group = staticmethod(group)
    footer_size = 20


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("writer", type=Path)
    parser.add_argument("recover", type=Path)
    parser.add_argument("legacy_recover", type=Path)
    args = parser.parse_args()
    Journal64Trial.writer = args.writer.resolve()
    Journal64.recover = Journal64Trial.recover = args.recover.resolve()
    Journal64.legacy_recover = args.legacy_recover.resolve()
    native_main(argv=[__file__])
