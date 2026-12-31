# SPDX-License-Identifier: Apache-2.0
"""Check that analytical history follows assigned commit order, including overwritten versions."""

from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import history
from test_store import expected, FULL, segment_path, write_segment


class History(unittest.TestCase):
    def test_interleaved_versions(self):
        slots = [dict(sequence=i + 1) for i in range(512)]
        # Reordering concurrent keys preserves aggregates but changes PAX bytes.
        original, output = history.model(slots)
        slots[0], slots[1] = slots[1], slots[0]
        changed, answer = history.model(slots)
        self.assertNotEqual(original, changed)
        self.assertEqual(output, answer)
        rows = [(i % 64, i // 64 + 1, *range(2, 1500)) for i in range(len(slots))]
        rows[0], rows[1] = rows[1], rows[0]
        with TemporaryDirectory() as work:
            folder = Path(work)
            write_segment(folder, 1, 1, rows)
            self.assertEqual(sha256(segment_path(folder, 1).read_bytes()).hexdigest(), changed)
        self.assertEqual(expected([rows], FULL).decode(), answer)

    def test_missing_or_duplicate_commit(self):
        with self.assertRaises(ValueError):
            history.model([dict(sequence=i+1) for i in range(255)])
        with self.assertRaises(ValueError):
            history.model([dict(sequence=1)] * 256)

    def test_archive_rejects_bad_placement_and_impossible_admission(self):
        slots = [dict(sequence=i + 1) for i in range(256)]
        with self.assertRaisesRegex(ValueError, "mode or CPU"):
            history.render([dict(mode="Shared CPU", cpu=2)], slots, "chunk", dict(server=0, worker=2))
        with self.assertRaisesRegex(ValueError, "admission budget"):
            history.validate(dict(elapsed_ns=1, ack="1\n", mode="Paced export"), 256, "chunk", "", "")
