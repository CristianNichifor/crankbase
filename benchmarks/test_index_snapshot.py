# SPDX-License-Identifier: Apache-2.0
"""Independently verify and corrupt the checkpointed current-key snapshot."""

import argparse
from pathlib import Path
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest

SEED = 14695981039346656037
SPAN = 8
KEYS = 64
WIDTH = 1500
HEADER = struct.Struct("<4sHHIQ")
VALUES = struct.Struct(f"<{WIDTH}Q")
FRAME_BYTES = HEADER.size + VALUES.size
LIVE_MAGIC = int.from_bytes(b"CBLI0001", "little")
MANIFEST_MAGIC = 0x314D4247


def hash_from(seed, data):
    value = seed
    for byte in data:
        value = ((value ^ byte) * 1099511628211) & 0xFFFFFFFFFFFFFFFF
    return value


def rows(high):
    versions = [0] * 4
    for index in range(high):
        key = index if index < 4 else index % 2
        versions[key] += 1
        yield key, versions[key]


def expected_frame(key, version, sequence):
    values = [0] * WIDTH
    values[:2] = key, version
    for column in range(2, WIDTH):
        values[column] = (key << 48) + (version << 16) + column
    return HEADER.pack(b"CBU1", WIDTH, 0, 1, sequence) + VALUES.pack(*values)


def latest_frames(high):
    latest = {}
    for sequence, (key, version) in enumerate(rows(high), 1):
        latest[key] = expected_frame(key, version, sequence)
    return latest


def checkpoint_chain(store, generation):
    chain = SEED
    for gen in range(1, generation + 1):
        path = store / f"m{gen:016x}"
        data = path.read_bytes()
        if len(data) != 64:
            raise AssertionError(f"bad generation manifest length for {gen}")
        words = struct.unpack("<8Q", data)
        if words[:4] != (MANIFEST_MAGIC, 1, SPAN, gen):
            raise AssertionError(f"bad generation manifest header for {gen}")
        if words[7] != hash_from(SEED, data[:-8]):
            raise AssertionError(f"bad generation manifest checksum for {gen}")
        chain = hash_from(chain, struct.pack("<4Q", gen, words[4], words[5], words[6]))
    return chain


def snapshot_bytes(store, generation, high):
    frames = latest_frames(high)
    ordered = b"".join(frames[key] for key in sorted(frames))
    base_high = generation * SPAN
    body = (struct.pack("<5Q", LIVE_MAGIC, generation, base_high,
                        checkpoint_chain(store, generation), len(frames)) + ordered)
    return body + struct.pack("<Q", hash_from(SEED, body))


def seal_body(body):
    body = bytes(body)
    return body + struct.pack("<Q", hash_from(SEED, body))


def reseal(data):
    return seal_body(data[:-8])


def update_frame(data, frame_number, offset, replacement):
    result = bytearray(data)
    start = 40 + frame_number * FRAME_BYTES + offset
    result[start:start + len(replacement)] = replacement
    return reseal(result)


@unittest.skipUnless(__name__ == "__main__", "needs native online, exporter and indexed snapshot programs")
class IndexedSnapshot(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cb-index-snapshot-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = self.root / "store"
        self.store.mkdir()
        self.live = self.root / "PRIMARY.live"

    def generate(self, high):
        with serve(compiler, online, self.root, stdout=subprocess.DEVNULL) as (peer, _):
            for sequence, (key, version) in enumerate(rows(high), 1):
                peer.sendall(packet(key, version))
                self.assertEqual(receive(peer), (sequence, sequence))
        generations = high // SPAN
        for generation in range(1, generations + 1):
            result = subprocess.run([exporter], cwd=self.root, capture_output=True, timeout=30)
            self.assertEqual((result.returncode, result.stdout), (0, f"{generation}\n".encode()), result.stderr[:240])
        return generations * SPAN

    def invoke(self, request):
        return subprocess.run([indexed], cwd=self.root, input=request, capture_output=True, timeout=30)

    def build(self, expected_high):
        result = self.invoke(b"B")
        self.assertEqual(result.returncode, 0, result.stderr[:240])
        self.assertEqual(result.stdout, struct.pack("<Q", expected_high))
        expected = snapshot_bytes(self.store, expected_high // SPAN, expected_high)
        self.assertEqual(self.live.read_bytes(), expected)
        return expected

    def query(self, keys, base_high, current_high):
        request = b"Q" + b"".join(struct.pack("<Q", key) for key in keys)
        result = self.invoke(request)
        self.assertEqual(result.returncode, 0, result.stderr[:240])
        self.assertEqual(len(result.stdout), 16 + len(keys) * FRAME_BYTES)
        self.assertEqual(struct.unpack_from("<2Q", result.stdout), (base_high, current_high))
        current = latest_frames(current_high)
        expected_rows = b"".join(current.get(key, bytes(FRAME_BYTES)) for key in keys)
        self.assertEqual(result.stdout[16:], expected_rows)

    def test_exact_checkpoint_snapshot_and_offline_tail_queries(self):
        self.assertEqual(self.generate(27), 24)
        modeled = self.build(24)
        self.assertEqual(struct.unpack_from("<5Q", modeled),
                         (LIVE_MAGIC, 3, 24, checkpoint_chain(self.store, 3), 4))
        self.query([3, 0, 63, 1, 0], 24, 27)

    def test_build_fails_without_a_contiguous_checkpoint_prefix(self):
        self.generate(7)
        self.assertFalse(any(self.store.glob("m*")))
        result = self.invoke(b"B")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"")
        self.assertFalse(self.live.exists())

    def test_rejects_resealed_structural_and_semantic_corruption(self):
        self.generate(27)
        original = self.build(24)
        body = bytearray(original[:-8])
        cases = []

        for word_index, value in ((0, LIVE_MAGIC ^ 1), (1, 0), (2, 23), (3, 1), (4, 5)):
            damaged = bytearray(body)
            struct.pack_into("<Q", damaged, word_index * 8, value)
            cases.append((f"header word {word_index}", seal_body(damaged)))

        # Every frame mutation is resealed so rejection must come from the
        # frame shape, key order/uniqueness, or canonical replay check.
        cases.extend((
            ("bad magic", update_frame(original, 0, 0, b"NOPE")),
            ("bad width", update_frame(original, 0, 4, struct.pack("<H", WIDTH - 1))),
            ("bad flags", update_frame(original, 0, 6, struct.pack("<H", 1))),
            ("bad row count", update_frame(original, 0, 8, struct.pack("<I", 2))),
            ("bad sequence", update_frame(original, 0, 12, struct.pack("<Q", 999))),
            ("out-of-range key", update_frame(original, 0, HEADER.size, struct.pack("<Q", KEYS))),
            # Keep all frame checksums valid while violating sorted unique keys.
            ("reordered frames", seal_body(body[:40] + body[40 + FRAME_BYTES:40 + 2 * FRAME_BYTES]
                                            + body[40:40 + FRAME_BYTES]
                                            + body[40 + 2 * FRAME_BYTES:])),
            ("duplicate key", seal_body(body[:40] + body[40:40 + FRAME_BYTES]
                                         + body[40:40 + FRAME_BYTES]
                                         + body[40 + 2 * FRAME_BYTES:])),
            # Structurally valid CBU1, but not the canonical replay winner.
            ("changed winner value", update_frame(original, 0, HEADER.size + 2 * 8,
                                                   struct.pack("<Q", 0xBAD))),
        ))
        for label, damaged in cases:
            with self.subTest(case=label):
                self.live.write_bytes(damaged)
                result = self.invoke(b"Q" + struct.pack("<Q", 0))
                self.assertEqual(result.returncode, 3, label)
                self.assertEqual(result.stdout, b"", label)


if __name__ == "__main__":
    from resident import serve
    from test_generations import SPAN as GENERATION_SPAN
    from test_row_server import receive
    from test_updates import packet
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("generations", type=Path)
    args = parser.parse_args()
    compiler, out = (path.resolve() for path in (args.compiler, args.generations))
    # The generation fixture builder uses a reduced eight-row span.
    if GENERATION_SPAN != SPAN:
        raise RuntimeError(f"expected SPAN={SPAN}, got {GENERATION_SPAN}")
    online = out / "online/program"
    exporter = out / "export_generation/program"
    indexed = out / "indexed_current/program"
    native_main(argv=[__file__])
