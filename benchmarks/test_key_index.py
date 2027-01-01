# SPDX-License-Identifier: Apache-2.0
"""Check the bounded primary key index against an independent byte model."""

import argparse
from collections import OrderedDict
from pathlib import Path
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest

FRAME = 12020
HEADER = struct.Struct("<4sHHIQ")
ROW = struct.Struct("<1500Q")
PRIMARY = Path("PRIMARY")
ROWS = Path("ROWS")
MASK = (1 << 64) - 1


def fnv64(data):
    value = 0xCBF29CE484222325
    for byte in data:
        value = ((value ^ byte) * 0x100000001B3) & MASK
    return value


def row_bytes(keys):
    versions = {}
    result = bytearray()
    for ordinal, key in enumerate(keys, 1):
        version = versions.get(key, 0) + 1
        versions[key] = version
        result.extend(HEADER.pack(b"CBU1", 1500, 0, 1, ordinal))
        result.extend(ROW.pack(key, version, *range(2, 1500)))
    return bytes(result)


def expected_index(data):
    newest = {}
    for ordinal, offset in enumerate(range(0, len(data), FRAME), 1):
        frame = data[offset:offset + FRAME]
        _, _, _, _, sequence = HEADER.unpack_from(frame)
        key, version = struct.unpack_from("<QQ", frame, HEADER.size)
        assert sequence == ordinal
        newest[key] = (version, ordinal, fnv64(frame))
    body = bytearray(struct.pack("<4Q", 0x3130303058494243, len(data) // FRAME,
                                 len(newest), fnv64(data)))
    for key, (version, ordinal, digest) in sorted(newest.items()):
        body.extend(struct.pack("<4Q", key, version, ordinal, digest))
    body.extend(struct.pack("<Q", fnv64(body)))
    return bytes(body), newest


@unittest.skipUnless(__name__ == "__main__", "needs native primary key index")
class KeyIndex(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cb-key-index-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def invoke(self, data, expected=None):
        run = subprocess.run([str(binary)], cwd=self.root, input=data,
                             capture_output=True, timeout=60)
        self.assertEqual(run.returncode, 0 if expected is not None else 1,
                         run.stderr[:240])
        self.assertEqual(run.stdout, expected or b"")
        return run

    def build(self, expected=True):
        return self.invoke(b"B", b"" if expected else None)

    def query(self, keys, state, hot=None):
        cache = OrderedDict() if hot is None else hot
        expected = bytearray()
        for key in keys:
            found = state.get(key)
            hit = int(found is not None and key in cache)
            if found is None:
                expected.extend(struct.pack("<4Q", 0, 0, 0, 0))
            else:
                version, ordinal, digest = found
                expected.extend(struct.pack("<4Q", version, ordinal, digest, hit))
                if key not in cache:
                    cache[key] = None
                    if len(cache) > 64:
                        cache.popitem(last=False)
        return b"Q" + b"".join(struct.pack("<Q", key) for key in keys), bytes(expected), cache

    def test_exact_index_and_independent_lookups(self):
        # 4096 unique keys, each written twice; deliberately non-sorted and
        # containing the full u64 extremes.
        keys = [0, MASK, 1 << 63, 1, 0x8000000000000001]
        keys.extend((i * 4051) % 4091 + 5 for i in range(4091))
        keys = keys[:4096] + keys[:4096]
        data = row_bytes(keys)
        self.assertEqual(len(data), 8192 * FRAME)
        self.root.joinpath(ROWS).write_bytes(data)
        expected, state = expected_index(data)
        self.build()
        self.assertEqual((self.root / PRIMARY).read_bytes(), expected)

        # Exercise 100+ distinct lookups, misses and hot hits across the
        # 64-entry FIFO boundary, then reopen to prove the cache resets.
        requested = list(state)[:80] + list(state)[:10] + [MASK, 0xDEADBEEF]
        payload, result, _ = self.query(requested, state)
        self.invoke(payload, result)
        self.invoke(payload, result)

    def test_readiness_requires_validated_source(self):
        data = row_bytes([42, 42])
        self.root.joinpath(ROWS).write_bytes(data)
        self.build()
        query, reply, _ = self.query([42, 42, 0], expected_index(data)[1])
        self.invoke(b"W" + query[1:], b"R" + reply)
        truncated = subprocess.run([str(binary)], cwd=self.root, input=b"Wx",
                                   capture_output=True, timeout=60)
        self.assertEqual((truncated.returncode, truncated.stdout), (1, b"R"))
        self.root.joinpath(ROWS).write_bytes(data[:-1])
        self.invoke(b"W")

    def test_fifo_eviction_and_reopen(self):
        keys = list(range(1, 130))
        data = row_bytes(keys)
        self.root.joinpath(ROWS).write_bytes(data)
        self.build()
        _, state = expected_index(data)
        # Hits on 1 must not change its FIFO position. Missing keys take
        # no slots. The 65th distinct key then evicts 1.
        keys = list(range(1, 65)) + [1, 1, MASK, 1, 65, 1, 65, 2, 66, 65]
        payload, result, _ = self.query(keys, state)
        self.invoke(payload, result)
        payload, cold, _ = self.query([65, 65, 1, 1], state)
        self.invoke(payload, cold)
        self.invoke(b"Q" + bytes(7))
        self.invoke(b"Bextra")

    def test_stale_corrupt_and_failed_rebuild_preserves_index(self):
        data = row_bytes([7, 9, 7, 11])
        (self.root / ROWS).write_bytes(data)
        self.build()
        original = (self.root / PRIMARY).read_bytes()
        query, _, _ = self.query([7], expected_index(data)[1])

        # Stale source detection and damaged index detection reject queries.
        (self.root / ROWS).write_bytes(row_bytes([7, 9, 8, 11]))
        self.invoke(query)
        # Another builder owns publication. Never remove its marker.
        lock = self.root / "PRIMARY.BUILD"
        lock.touch()
        self.build(False)
        self.assertTrue(lock.exists())
        lock.unlink()
        self.assertEqual((self.root / PRIMARY).read_bytes(), original)
        (self.root / ROWS).write_bytes(data)
        # Bind the index to the latest version even when the stale entry
        # refers to a real earlier frame and both checksums are consistent.
        stale = bytearray(original)
        struct.pack_into("<4Q", stale, 32, 7, 1, 1, fnv64(data[:FRAME]))
        struct.pack_into("<Q", stale, len(stale) - 8, fnv64(stale[:-8]))
        for broken in (stale, original[:-1], original + b"x", bytes([original[0] ^ 1]) + original[1:]):
            (self.root / PRIMARY).write_bytes(broken)
            self.invoke(query)
            self.build()
            self.assertEqual((self.root / PRIMARY).read_bytes(), original)

    def test_archive_matches_recovered_current_before_and_after_rotation(self):
        store = self.root / "store"
        store.mkdir()
        frames = [packet(63, 1, 1), packet(0, 1, 2), packet(63, 2, 3)]
        (store / "JOURNAL").write_bytes(group(1, frames[:2]) + group(3, frames[2:]))

        def verify():
            archive = subprocess.check_output([out / "journal_archive/program"], cwd=self.root, timeout=30)
            source = subprocess.check_output([out / "key_rows/program"], input=archive, timeout=30)
            self.assertTrue(source == b"".join(frames))
            (self.root / ROWS).write_bytes(source)
            self.build()
            expected, state = expected_index(source)
            self.assertEqual((self.root / PRIMARY).read_bytes(), expected)
            payload, answer, _ = self.query([0, 63, 2, 63], state)
            self.invoke(payload, answer)
            recovered = subprocess.check_output([out / "journal_current/program"], cwd=self.root, timeout=30)
            winners = [frames[state[key][1] - 1] for key in sorted(state)]
            self.assertTrue(b"".join(winners) == recovered)
            return archive

        before = verify()
        self.assertEqual(subprocess.check_output([out / "rotate/program"], cwd=self.root, timeout=30), b"3\n")
        self.assertEqual(verify(), before)
        frames.append(packet(0, 2, 4))
        with (store / "JOURNAL.NEXT").open("ab") as tail:
            tail.write(group(4, frames[-1:]))
        verify()
        for bad in (before[:-1], before + b"x", b"XXXX" + before[4:],
                    before[:12] + struct.pack("<Q", 2) + before[20:]):
            result = subprocess.run([out / "key_rows/program"], input=bad, capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 1)

    def test_invalid_rows_and_torn_records_do_not_replace_primary(self):
        data = row_bytes([0, MASK, 0])
        (self.root / ROWS).write_bytes(data)
        self.build()
        original = (self.root / PRIMARY).read_bytes()
        bad_inputs = [data[:-1], data + b"x"]
        bad_sequence = bytearray(data)
        struct.pack_into("<Q", bad_sequence, 12, 4)
        bad_inputs.append(bytes(bad_sequence))
        bad_version = bytearray(data)
        struct.pack_into("<Q", bad_version, FRAME + HEADER.size + 8, 4)
        bad_inputs.append(bytes(bad_version))
        for damaged in bad_inputs:
            with self.subTest(length=len(damaged)):
                (self.root / ROWS).write_bytes(damaged)
                self.build(False)
                self.assertEqual((self.root / PRIMARY).read_bytes(), original)


if __name__ == "__main__":
    from test_journal64 import group
    from test_updates import packet
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    binary = parser.parse_args().binary.resolve()
    out = binary.parent.parent
    native_main(argv=[__file__])
