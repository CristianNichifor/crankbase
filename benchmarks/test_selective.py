# SPDX-License-Identifier: Apache-2.0
"""Check selective column reads against strict segment and index validation."""

import argparse
from pathlib import Path
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest
import zlib

if __package__:
    from .test_query import MAX, STRIDE
    from .test_store import expected, segment_path, write_manifest, write_segment
else:
    from test_query import MAX, STRIDE
    from test_store import expected, segment_path, write_manifest, write_segment

SEGMENT_MAGIC = 0x31534243
INDEX_MAGIC = 0x31584343
INDEX_VERSION = 1
HEADER_BYTES = 10 * 8
COLUMN_BYTES = STRIDE * 8


def sidecar_path(root, segment_id):
    name = segment_path(root, segment_id).name
    return root / ("c" + name[1:])


def expected_sidecar(root, descriptor, width):
    batch_id, segment_id, rows, entry_checksum = descriptor
    segment = segment_path(root, segment_id).read_bytes()
    pages = (rows + STRIDE - 1) // STRIDE
    prefix = bytearray(struct.pack(
        "<8Q", INDEX_MAGIC, INDEX_VERSION, width, batch_id, segment_id,
        rows, entry_checksum, pages,
    ))
    for column in range(width):
        crc = 0
        for page in range(pages):
            start = HEADER_BYTES + page * width * COLUMN_BYTES + column * COLUMN_BYTES
            crc = zlib.crc32(segment[start:start + COLUMN_BYTES], crc)
        prefix.extend(struct.pack("<I", crc))
    prefix.extend(struct.pack("<I", zlib.crc32(prefix)))
    return bytes(prefix)


def rewrite_index_crc(data):
    changed = bytearray(data)
    struct.pack_into("<I", changed, len(changed) - 4, zlib.crc32(changed[:-4]))
    return bytes(changed)


@unittest.skipUnless(__name__ == "__main__", "needs hosted indexer and readers")
class SelectiveIndex(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cb-selective-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def publish(self, batches):
        width = len(batches[0][0])
        descriptors = [
            write_segment(self.root, 10 + i, 20 + i, rows)
            for i, rows in enumerate(batches)
        ]
        write_manifest(self.root, width, descriptors)
        return width, descriptors

    def index(self, count=None):
        run = subprocess.run([str(indexer)], cwd=self.root, capture_output=True, timeout=60)
        self.assertEqual(run.returncode, 0 if count is not None else 1, run.stderr[:240])
        self.assertEqual(run.stdout, b"" if count is None else f"{count}\n".encode())
        return run

    def invoke(self, executable, projection, result=None):
        run = subprocess.run(
            [str(executable)], cwd=self.root, input=struct.pack("<H", projection),
            capture_output=True, timeout=60,
        )
        self.assertEqual(run.returncode, 1 if result is None else 0, run.stderr[:240])
        self.assertEqual(run.stdout, result or b"")
        return run

    def check_projections(self, batches, projections):
        for projection in projections:
            with self.subTest(projection=projection):
                result = expected(batches, projection)
                self.invoke(strict_reader, projection, result)
                self.invoke(selective, projection, result)

    def test_sidecar_bytes_and_multi_page_multi_segment_reads(self):
        first = [((i * 13) % 251, i + 17, (i * 9) % 997) for i in range(STRIDE + 1)]
        second = [(255, 7, 991), (0, 3, 5), (256, 100, 8)]
        batches = [first, second]
        width, descriptors = self.publish(batches)
        self.assertEqual(self.index(len(batches)).stdout, b"2\n")
        for descriptor in descriptors:
            path = sidecar_path(self.root, descriptor[1])
            self.assertEqual(path.read_bytes(), expected_sidecar(self.root, descriptor, width))
        self.check_projections(batches, (0, 1, 2))

    def test_selective_requires_sidecars_and_rejects_bad_metadata(self):
        batches = [[(i, i + 5, i + 11) for i in range(STRIDE + 1)]]
        width, descriptors = self.publish(batches)
        descriptor = descriptors[0]
        path = sidecar_path(self.root, descriptor[1])
        self.invoke(selective, 1)
        self.index(1)
        original = path.read_bytes()
        self.assertEqual(original, expected_sidecar(self.root, descriptor, width))

        bad_crc = bytearray(original)
        bad_crc[-1] ^= 1
        for damaged in (original[:-1], original + b"\x00", bytes(bad_crc),
                        bytes([original[0] ^ 1]) + original[1:]):
            with self.subTest(sidecar_size=len(damaged), content=damaged[:8]):
                path.write_bytes(damaged)
                self.invoke(selective, 1)
        path.write_bytes(original)

        # All duplicated metadata fields are independently rejected, even
        # with a valid outer CRC on the altered sidecar.
        original_words = list(struct.unpack_from("<8Q", original))
        replacements = (
            (0, INDEX_MAGIC ^ 1), (1, 2), (2, width + 1),
            (3, descriptor[0] + 1), (4, descriptor[1] + 1),
            (5, descriptor[2] + 1), (6, descriptor[3] ^ 1),
            (7, original_words[7] + 1),
        )
        for field, value in replacements:
            with self.subTest(field=field, value=value):
                changed = bytearray(original)
                struct.pack_into("<Q", changed, field * 8, value)
                path.write_bytes(rewrite_index_crc(changed))
                self.invoke(selective, 1)
        path.write_bytes(original)
        self.check_projections(batches, (0, 1, 2))

    def test_header_and_length_corruption_rejected_by_all_tools(self):
        batches = [[(i, i + 10, i + 20) for i in range(STRIDE + 1)]]
        width, descriptors = self.publish(batches)
        descriptor = descriptors[0]
        seg = segment_path(self.root, descriptor[1])
        sidecar = sidecar_path(self.root, descriptor[1])
        self.index(1)
        original_segment = seg.read_bytes()
        original_index = sidecar.read_bytes()

        for damaged in (
            original_segment[:HEADER_BYTES - 1],
            original_segment[:-1],
            original_segment + b"\x00",
        ):
            with self.subTest(length=len(damaged)):
                seg.write_bytes(damaged)
                sidecar.write_bytes(original_index)
                self.invoke(strict_reader, 1)
                self.invoke(selective, 1)
                sidecar.unlink(missing_ok=True)
                self.index()
        seg.write_bytes(original_segment)
        sidecar.write_bytes(original_index)

        # Invalid segment format fields must be rejected even when unselected.
        for field, value in ((0, SEGMENT_MAGIC ^ 1), (1, 2), (2, 2), (3, 2),
                             (4, 2), (5, 1), (6, width + 1),
                             (7, descriptor[0] + 1), (8, descriptor[1] + 1),
                             (9, descriptor[2] + 1)):
            with self.subTest(header_field=field):
                changed = bytearray(original_segment)
                struct.pack_into("<Q", changed, field * 8, value)
                seg.write_bytes(changed)
                sidecar.write_bytes(original_index)
                self.invoke(strict_reader, 1)
                self.invoke(selective, 1)
                sidecar.unlink(missing_ok=True)
                self.index()
        seg.write_bytes(original_segment)
        sidecar.write_bytes(original_index)

    def test_selective_checks_key_selected_bytes_and_padding_only(self):
        batches = [[(i % 251, i + 3, i + 17) for i in range(STRIDE + 1)]]
        width, descriptors = self.publish(batches)
        descriptor = descriptors[0]
        seg = segment_path(self.root, descriptor[1])
        sidecar = sidecar_path(self.root, descriptor[1])
        self.index(1)
        original = seg.read_bytes()
        original_index = sidecar.read_bytes()
        second_page = HEADER_BYTES + width * COLUMN_BYTES
        corruptions = (
            (HEADER_BYTES, "changed key"),
            (HEADER_BYTES + COLUMN_BYTES, "changed selected live value"),
            (second_page + COLUMN_BYTES + 8, "changed selected padding"),
            (second_page + 8, "changed key padding"),
        )
        for offset, label in corruptions:
            with self.subTest(label=label):
                changed = bytearray(original)
                changed[offset] ^= 1
                seg.write_bytes(changed)
                self.invoke(selective, 1)
                self.invoke(strict_reader, 1)
                sidecar.unlink(missing_ok=True)
                self.index()
                sidecar.write_bytes(original_index)
        seg.write_bytes(original)
        sidecar.write_bytes(original_index)

        # Corruption in an unselected value column is intentionally invisible
        # to a selective projection. Strict validation and reindexing must fail.
        changed = bytearray(original)
        changed[HEADER_BYTES + 2 * COLUMN_BYTES] ^= 1
        seg.write_bytes(changed)
        self.invoke(selective, 1, expected(batches, 1))
        self.invoke(strict_reader, 1)
        sidecar.unlink(missing_ok=True)
        self.index()

    def test_selected_sum_overflow(self):
        batches = [[(0, MAX)], [(1, 1)]]
        width, descriptors = self.publish(batches)
        self.index(len(descriptors))
        self.invoke(strict_reader, 1)
        self.invoke(selective, 1)


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("indexer", type=Path)
    parser.add_argument("selective", type=Path)
    parser.add_argument("reader", type=Path)
    args = parser.parse_args()
    indexer, selective, strict_reader = (path.resolve() for path in
                                         (args.indexer, args.selective, args.reader))
    native_main(argv=[__file__])
