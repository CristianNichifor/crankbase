# SPDX-License-Identifier: Apache-2.0
"""Check the native row store command-line program against an independent model."""

import argparse
import random
import struct
import subprocess
import unittest
from pathlib import Path

MAGIC = 0x31574243
MASK64 = (1 << 64) - 1
FNV_OFFSET = 0xCBF29CE484222325
FNV_PRIME = 0x100000001B3


def word(value):
    return struct.pack("<Q", value)


def checksum(data):
    value = FNV_OFFSET
    for byte in data:
        value = ((value ^ byte) * FNV_PRIME) & MASK64
    return value


def frame(batch_id, sequence, rows, *, declared_bytes=None, checksum_delta=0):
    """Build a little-endian frame, including a valid checksum by default."""
    words = [MAGIC, 1, 0 if declared_bytes is None else declared_bytes,
             batch_id, sequence, len(rows)]
    for key, value, deleted in rows:
        words.extend((key, value, int(deleted)))
    body = b"".join(word(item) for item in words)
    actual_bytes = len(body) + 8
    if declared_bytes is None:
        words[2] = actual_bytes
        body = b"".join(word(item) for item in words)
    return body + word((checksum(body) + checksum_delta) & MASK64)


def replace_word(encoded, index, value):
    """Replace a word and recompute its frame checksum."""
    body = bytearray(encoded[:-8])
    body[index * 8:(index + 1) * 8] = word(value)
    return bytes(body) + word(checksum(body))


def request(frames, key, snapshot, *, committed_bytes=None):
    data = b"".join(frames)
    if committed_bytes is None:
        committed_bytes = len(data)
    return word(key) + word(snapshot) + word(committed_bytes) + data


def expected_output(frames_rows, key, snapshot):
    """Reference model where each committed frame is one visible sequence."""
    sequence = len(frames_rows)
    versions = sum(len(batch) for batch in frames_rows)
    visible = []
    for frame_sequence, batch in enumerate(frames_rows, 1):
        if frame_sequence > snapshot:
            continue
        for row_key, value, deleted in batch:
            if row_key == key:
                visible.append((frame_sequence, value, deleted))
    if not visible:
        found, value = 0, 0
    else:
        _, value, deleted = visible[-1]
        found = int(not deleted)
        if deleted:
            value = 0
    return f"{sequence}\n{versions}\n{found}\n{value}\n".encode()


def make_batches(batches):
    frames = []
    for index, rows in enumerate(batches, 1):
        frames.append(frame(index, index, rows))
    return frames


@unittest.skipUnless(__name__ == "__main__", "needs row program path")
class NativeRow(unittest.TestCase):
    def run_program(self, data, *, success=True, expected=None):
        result = subprocess.run([str(program)], input=data, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, check=False, timeout=10)
        if success:
            self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
            self.assertEqual(result.stdout, expected)
        else:
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stdout, b"")
        return result

    def assert_query(self, batches, key, snapshot):
        frames = make_batches(batches)
        self.run_program(request(frames, key, snapshot), expected=expected_output(batches, key, snapshot))

    def test_empty_and_basic_visibility(self):
        self.run_program(request([], 9, 0), expected=b"0\n0\n0\n0\n")
        batches = [
            [(7, MASK64, False), (9, 3, False)],
            [(7, 0, True)],
            [(7, 11, False)],
        ]
        self.assert_query(batches, 7, 0)
        self.assert_query(batches, 7, 1)
        self.assert_query(batches, 7, 2)
        self.assert_query(batches, 7, 3)
        self.assert_query(batches, 8, 3)
        self.assert_query(batches, 9, 1)

    def test_seeded_reference_model(self):
        rng = random.Random(0xCB06)
        keys = [0, 1, 2, MASK64, 1 << 63, 0x0123456789ABCDEF]
        batches = []
        for _ in range(12):
            count = rng.randint(1, min(6, len(keys)))
            chosen = rng.sample(keys, count)
            rows = []
            for key in chosen:
                deleted = rng.randrange(5) == 0
                value = 0 if deleted else rng.getrandbits(64)
                rows.append((key, value, deleted))
            batches.append(rows)
        frames = make_batches(batches)
        for _ in range(28):
            key = rng.choice(keys + [MASK64 - 1])
            snapshot = rng.randint(0, len(batches))
            with self.subTest(key=key, snapshot=snapshot):
                self.run_program(request(frames, key, snapshot),
                                 expected=expected_output(batches, key, snapshot))

    def test_maximum_capacities_and_distinct_deleted_keys(self):
        # Exactly 256 versions across sixteen legal batches, with 128 distinct
        # keys including keys first introduced by tombstones.
        keys = list(range(128))
        batches = []
        for batch in range(16):
            rows = []
            for offset in range(16):
                key = keys[(batch * 16 + offset) % 128]
                deleted = batch == 0 and offset >= 8
                rows.append((key, 0 if deleted else (1 << 63) + batch * 16 + offset, deleted))
            batches.append(rows)
        self.assert_query(batches, 0, 16)
        self.assert_query(batches, 127, 15)

    def test_one_key_full_history_and_nonconsecutive_batch_ids(self):
        frames = [frame(2 * n, n, [(MASK64, n, False)]) for n in range(1, 257)]
        self.run_program(request(frames, MASK64, 1), expected=b"256\n256\n1\n1\n")
        self.run_program(request(frames, MASK64, 0), expected=b"256\n256\n0\n0\n")
        self.run_program(request(frames, MASK64, 256), expected=b"256\n256\n1\n256\n")

    def test_torn_request_and_corrupt_second_frame(self):
        first = frame(3, 1, [(42, 0, False)])
        last = frame(MASK64, 2, [(43, 7, False), (42, 0, True)])
        data = request([first, last], 42, 1)
        self.run_program(data, expected=b"2\n3\n1\n0\n")
        for cut in range(len(data)):
            with self.subTest(cut=cut):
                self.run_program(data[:cut], success=False)
        for offset in range(len(last)):
            damaged = bytearray(last)
            damaged[offset] ^= 1
            with self.subTest(offset=offset):
                self.run_program(request([first, damaged], 42, 1), success=False)

    def test_bad_frames_and_input_shapes(self):
        good1 = frame(1, 1, [(3, 5, False)])
        good2 = frame(2, 2, [(3, 0, True)])
        malformed = [
            request([], 0, 0, committed_bytes=1),               # short declared stream
            request([], 0, 0) + b"\x00",                        # bytes beyond committed area
            request([good1], 0, 0, committed_bytes=len(good1) + 8),  # truncation
            request([replace_word(good1, 0, MAGIC ^ 1)], 0, 0),   # bad magic
            request([replace_word(good1, 1, 2)], 0, 0),           # unsupported version
            request([good1[:-1]], 0, 0),                          # torn frame
            request([good1[:-8] + word(0)], 0, 0),                # bad checksum
            request([frame(1, 1, [(3, 5, False)], checksum_delta=1)], 0, 0),
            request([frame(1, 1, [(3, 5, False)], declared_bytes=len(good1) + 8)], 0, 0),
            request([frame(1, 1, [(3, 5, False)], declared_bytes=len(good1) - 8)], 0, 0),
            request([frame(1, 1, [(3, 5, False)])], 0, 2),     # snapshot past end
            request([frame(1, 1, [(3, 5, False)])], 0, MASK64),
            request([frame(1, 1, [])], 0, 0),                   # empty batch
            request([frame(1, 1, [(i, i, False) for i in range(17)])], 0, 0),
            request([frame(1, 1, [(3, 5, False), (3, 6, False)])], 0, 0),
            request([frame(1, 1, [(3, 5, True)])], 0, 0),       # delete value nonzero
            request([replace_word(frame(1, 1, [(3, 0, False)]), 8, 2)], 0, 0),  # bad delete flag
            request([frame(0, 1, [(3, 0, True)])], 0, 0),       # zero batch id
            request([frame(1, 2, [(3, 5, False)])], 0, 0),     # sequence gap
            request([frame(2, 0, [(3, 5, False)])], 0, 0),     # zero sequence
            request([good1, frame(1, 2, [(3, 6, False)])], 0, 0),  # nonincreasing batch id
            request([good1, frame(2, 3, [(3, 6, False)])], 0, 0),  # sequence gap
            request([good1, frame(2, 2, [(3, 6, False)])], 0, 0) + b"x",  # trailing byte
        ]
        for index, data in enumerate(malformed):
            with self.subTest(case=index):
                self.run_program(data, success=False)

    def test_version_and_key_capacity_overflow(self):
        # Valid maximum followed by one extra version must fail without output.
        full = []
        for batch_id in range(1, 17):
            full.append(frame(batch_id, batch_id,
                              [(i, batch_id + i, False) for i in range(16)]))
        overflow = frame(17, 17, [(0, 99, False)])
        self.run_program(request(full + [overflow], 0, 17), success=False)

        # A 129th distinct key is rejected even when total versions fit.
        batches = []
        for batch_id in range(1, 9):
            rows = [(batch_id * 16 + i, 0 if i == 0 else i, i == 0) for i in range(16)]
            batches.append(frame(batch_id, batch_id, rows))
        batches.append(frame(9, 9, [(144, 1, False)]))
        self.run_program(request(batches, 144, 9), success=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("program", type=Path)
    program = parser.parse_args().program.resolve()
    tests = unittest.main(argv=[__file__], exit=False)
    if not tests.result.wasSuccessful():
        raise SystemExit(1)
