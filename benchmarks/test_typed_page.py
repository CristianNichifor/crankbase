# SPDX-License-Identifier: Apache-2.0
"""Verify native typed PAGE serialization against an independent byte model."""

import argparse
from pathlib import Path
import shutil
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest

from test_catalog import BYTES, U64, UTF8, catalog, evolved, fnv64, initial, request
from density import candidates

PAGE_MAGIC = int.from_bytes(b"CBTP0001", "little")
SEED = 0xCBF29CE484222325


def value_payload(table_id, revision, column_id, rows, nulls, data, offsets=()):
    prefix = struct.pack("<4Q", table_id, revision, column_id, rows)
    variable_offsets = b"".join(struct.pack("<Q", value) for value in offsets)
    return prefix + bytes(nulls) + variable_offsets + bytes(data)


def framed(payloads):
    return b"".join(struct.pack("<Q", len(payload)) + payload for payload in payloads)


def frame_rows():
    rows = 4
    table_id, revision = 0x1020304050607080, 2
    return rows, table_id, revision, [
        value_payload(table_id, revision, 1, rows, b"\x00",
                      struct.pack("<4Q", 0, 7, (1 << 64) - 1, 41)),
        value_payload(table_id, revision, 2, rows, b"\x01", b"\xc3\xa9cat07",
                      (0, 0, 0, 2, 7)),
        value_payload(table_id, revision, 3, rows, b"\x02", b"\x00\xff\x7f",
                      (0, 2, 2, 2, 3)),
        value_payload(table_id, revision, 4, rows, b"\x02",
                      struct.pack("<4Q", 100, 0, 0, (1 << 64) - 1)),
    ]


def page_block(payload, kind):
    rows = struct.unpack_from("<Q", payload, 24)[0]
    bitmap_bytes = (rows + 7) // 8
    header = payload[:32]
    nulls = payload[32:32 + bitmap_bytes]
    if kind == U64:
        values = struct.unpack_from(f"<{rows}Q", payload, 32 + bitmap_bytes)
        words = min(candidates(values), key=lambda candidate: len(candidate[1]))[1]
        compressed = struct.pack(f"<{len(words)}Q", *words)
    else:
        offset_start = 32 + bitmap_bytes
        offsets = struct.unpack_from(f"<{rows + 1}Q", payload, offset_start)
        data_start = offset_start + (rows + 1) * 8
        data = payload[data_start:]
        if offsets[-1] != len(data) or any(value > 0xFFFF for value in offsets):
            raise ValueError("typed value offset cannot fit compact PAGE layout")
        compressed = struct.pack(f"<{rows + 1}H", *offsets) + data
    return header + nulls + compressed


def page_bytes(schema_bytes, payloads, schema):
    table_id = struct.unpack_from("<Q", schema_bytes, 16)[0]
    revision = struct.unpack_from("<Q", schema_bytes, 8)[0]
    rows = struct.unpack_from("<Q", payloads[0], 24)[0]
    schema_hash = fnv64(schema_bytes)
    body = bytearray(struct.pack("<6Q", PAGE_MAGIC, table_id, revision, schema_hash,
                                 len(schema), rows))
    for payload, (_, kind, _, _) in zip(payloads, schema, strict=True):
        block = page_block(payload, kind)
        body.extend(struct.pack("<Q", len(block)))
        body.extend(block)
    return bytes(body) + struct.pack("<Q", fnv64(body))


def alter_revision(payload, revision):
    changed = bytearray(payload)
    struct.pack_into("<Q", changed, 8, revision)
    return bytes(changed)


def reseal_page(data):
    body = bytes(data[:-8])
    return body + struct.pack("<Q", fnv64(body))


@unittest.skipUnless(__name__ == "__main__", "needs native catalog_tool and typed_page binaries")
class TypedPage(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cb-typed-page-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.catalog_path = self.root / "CATALOG"
        self.page_path = self.root / "PAGE"
        self.seed_schema()

    def seed_schema(self):
        result = request(catalog_tool, self.root, "put", initial())
        self.assertEqual(result.returncode, 0, result.stderr[:240])
        result = request(catalog_tool, self.root, "add", evolved())
        self.assertEqual(result.returncode, 0, result.stderr[:240])
        self.schema = evolved()
        self.columns = [(1, U64, False, "account"), (2, UTF8, True, "label"),
                        (3, BYTES, True, "payload"), (4, U64, True, "score")]

    def typed(self, command, payload=b""):
        return subprocess.run([typed_page], cwd=self.root, input=command.encode("ascii") + b"\n" + payload,
                              capture_output=True, timeout=30)

    def put(self, payloads, status=0):
        result = self.typed("put", framed(payloads))
        self.assertEqual(result.returncode, status, result.stderr[:240])
        return result

    def get(self, expected, status=0):
        result = self.typed("get")
        self.assertEqual(result.returncode, status, result.stderr[:240])
        if status == 0:
            self.assertEqual(result.stdout, expected)
        return result

    def test_exact_page_model_roundtrip_and_column_reads(self):
        rows, _, _, payloads = frame_rows()
        packed = framed(payloads)
        self.assertEqual(self.put(payloads).stdout, b"")
        expected = page_bytes(self.schema, payloads, self.columns)
        self.assertEqual(self.page_path.read_bytes(), expected)
        stamp = self.page_path.stat().st_mtime_ns
        self.assertEqual(self.put(payloads).returncode, 0)
        self.assertEqual(self.page_path.stat().st_mtime_ns, stamp)
        self.get(packed)
        for column_id, payload in zip((1, 2, 3, 4), payloads, strict=True):
            result = self.typed("col", struct.pack("<Q", column_id))
            self.assertEqual((result.returncode, result.stdout), (0, payload))
        self.assertEqual(self.typed("col", struct.pack("<Q", 99)).returncode, 1)

    def test_conflicting_put_schema_mismatch_and_revision_change(self):
        _, table_id, revision, payloads = frame_rows()
        self.put(payloads)
        changed = list(payloads)
        changed[0] = value_payload(table_id, revision, 1, 4, b"\x00",
                                   struct.pack("<4Q", 0, 7, (1 << 64) - 1, 42))
        before = self.page_path.read_bytes()
        self.put(changed, status=1)
        self.assertEqual(self.page_path.read_bytes(), before)

        stale = [alter_revision(payload, 3) for payload in payloads]
        self.put(stale, status=1)
        self.assertEqual(self.page_path.read_bytes(), before)
        self.get(framed(payloads))

        # An additive catalog revision cannot replace the schema under a PAGE.
        next_schema = catalog(3, self.columns + [(5, UTF8, True, "note")])
        result = request(catalog_tool, self.root, "add", next_schema)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.catalog_path.read_bytes(), self.schema)
        self.get(framed(payloads))

        # Isolate a deliberately changed CATALOG to prove PAGE reads bind to
        # the full schema hash and reject a stale stored page.
        with TemporaryDirectory(prefix="cb-typed-page-schema-") as temporary:
            isolated = Path(temporary)
            shutil.copyfile(self.page_path, isolated / "PAGE")
            (isolated / "CATALOG").write_bytes(next_schema)
            for command, payload in (("get", b""), ("col", struct.pack("<Q", 1))):
                result = subprocess.run([typed_page], cwd=isolated,
                                        input=command.encode("ascii") + b"\n" + payload,
                                        capture_output=True, timeout=30)
                self.assertNotEqual(result.returncode, 0)

    def test_rejects_mismatched_shapes_and_truncated_streams(self):
        _, table_id, revision, payloads = frame_rows()
        invalid = [
            framed(payloads[:-1]),
            framed([payloads[0], alter_revision(payloads[1], revision + 1), *payloads[2:]]),
            framed([value_payload(table_id + 1, revision, 1, 4, b"\x00",
                                  struct.pack("<4Q", 0, 7, 9, 41)), *payloads[1:]]),
            framed([value_payload(table_id, revision, 2, 3, b"\x00", b"\x00\x01\x02",
                                  (0, 1, 2, 3)), *payloads[1:]]),
            framed([payloads[0], payloads[1][:-1], *payloads[2:]]),
            struct.pack("<Q", len(payloads[0]) + 1) + payloads[0],
            framed([payloads[0], payloads[1], payloads[2], alter_revision(payloads[3], 1)]),
        ]
        for request in invalid:
            with self.subTest(length=len(request)):
                self.assertNotEqual(self.typed("put", request).returncode, 0)
                self.assertFalse(self.page_path.exists())

    def test_row_count_capacity_boundaries(self):
        for rows in (1, 256):
            with self.subTest(rows=rows):
                self.setUpFreshPage()
                payloads = self.zero_columns(rows)
                self.assertEqual(self.put(payloads).returncode, 0)
                self.get(framed(payloads))
                self.assertEqual(self.page_path.read_bytes(), page_bytes(self.schema, payloads, self.columns))

        self.setUpFreshPage()
        too_many = self.zero_columns(257)
        self.put(too_many, status=1)
        self.assertFalse(self.page_path.exists())

    def test_maximum_schema_width_value_bytes_and_page_rows(self):
        columns = [(index + 1, BYTES, True, f"blob{index:02d}") for index in range(64)]
        self.schema = catalog(1, columns, table_id=0x77553311, table="wide")
        self.columns = columns
        self.catalog_path.write_bytes(self.schema)
        rows = 256
        table_id, revision = 0x77553311, 1
        nulls = bytes(32)
        data = bytes(index % 251 for index in range(65535))
        offsets = tuple(index * 65535 // rows for index in range(rows + 1))
        self.assertEqual(offsets[-1], 65535)
        payloads = [value_payload(table_id, revision, column_id, rows, nulls, data, offsets)
                    for column_id, _, _, _ in columns]
        self.assertEqual(self.put(payloads).returncode, 0)
        self.assertEqual(self.page_path.read_bytes(), page_bytes(self.schema, payloads, columns))
        self.get(framed(payloads))
        result = self.typed("col", struct.pack("<Q", 64))
        self.assertEqual((result.returncode, result.stdout), (0, payloads[-1]))

    def setUpFreshPage(self):
        self.page_path.unlink(missing_ok=True)

    def zero_columns(self, rows):
        table_id, revision = 0x1020304050607080, 2
        nulls = bytes((rows + 7) // 8)
        values = bytes(rows * 8)
        offsets = tuple(0 for _ in range(rows + 1))
        return [
            value_payload(table_id, revision, 1, rows, nulls, values),
            value_payload(table_id, revision, 2, rows, nulls, b"", offsets),
            value_payload(table_id, revision, 3, rows, nulls, b"", offsets),
            value_payload(table_id, revision, 4, rows, nulls, values),
        ]

    def test_corrupt_page_is_rejected(self):
        _, _, _, payloads = frame_rows()
        self.put(payloads)
        original = self.page_path.read_bytes()
        for at in (0, 7, 40, len(original) // 2, len(original) - 1):
            damaged = bytearray(original)
            damaged[at] ^= 0x80
            self.page_path.write_bytes(damaged)
            with self.subTest(at=at):
                self.get(b"", status=1)
                result = self.typed("col", struct.pack("<Q", 2))
                self.assertNotEqual(result.returncode, 0)
        # Also reseal malformed headers and inner typed blocks. Their rejection
        # must come from schema/density/offset validation, not only page checksum.
        changed_header = bytearray(original)
        changed_header[16] ^= 1
        resealed = [reseal_page(changed_header)]
        first_block_size = struct.unpack_from("<Q", original, 48)[0]
        density_checksum = bytearray(original)
        checksum_at = 56 + first_block_size - 8
        density_checksum[checksum_at] ^= 1
        resealed.append(reseal_page(density_checksum))
        cursor = 48
        cursor += 8 + struct.unpack_from("<Q", original, cursor)[0]
        # Label starts here: its first compact offset must be zero.
        malformed_offset = bytearray(original)
        malformed_offset[cursor + 8 + 32 + 1] = 1
        resealed.append(reseal_page(malformed_offset))
        for damaged in resealed:
            self.page_path.write_bytes(damaged)
            self.get(b"", status=1)

        self.page_path.write_bytes(original)
        self.get(framed(payloads))


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    compiler, out = (path.resolve() for path in (args.compiler, args.out))
    catalog_tool = out / "catalog_tool/program"
    typed_page = out / "typed_page/program"
    native_main(argv=[__file__])
