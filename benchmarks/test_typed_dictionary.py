# SPDX-License-Identifier: Apache-2.0
"""Check typed CBTP0002 dictionary pages, queries and CBTP0001 compatibility."""

import argparse
from pathlib import Path
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest

from test_catalog import BYTES, U64, UTF8, evolved, initial, request
from test_string_dictionary import encode as encode_strings
from test_typed_page import fnv64, frame_rows, framed, page_bytes, value_payload

PAGE2_MAGIC = int.from_bytes(b"CBTP0002", "little")


def block_parts(payload):
    rows = struct.unpack_from("<Q", payload, 24)[0]
    bitmap_bytes = (rows + 7) // 8
    common = 32 + bitmap_bytes
    nulls = payload[32:common]
    offsets_at = common
    offsets = struct.unpack_from(f"<{rows + 1}Q", payload, offsets_at)
    data_at = offsets_at + (rows + 1) * 8
    data = payload[data_at:]
    values = []
    for row in range(rows):
        if nulls[row // 8] & (1 << (row % 8)):
            values.append(None)
        else:
            values.append(data[offsets[row]:offsets[row + 1]])
    return rows, nulls, offsets, data, values


def typed_dictionary_block(payload, kind, forced_mode=None):
    rows = struct.unpack_from("<Q", payload, 24)[0]
    bitmap_bytes = (rows + 7) // 8
    header = payload[:32]
    nulls = payload[32:32 + bitmap_bytes]
    if kind == U64:
        values = struct.unpack_from(f"<{rows}Q", payload, 32 + bitmap_bytes)
        # Numeric blocks retain CBTP0001's canonical density encoding.
        from density import candidates
        words = min(candidates(values), key=lambda candidate: len(candidate[1]))[1]
        return header + nulls + struct.pack(f"<{len(words)}Q", *words)

    _, _, offsets, data, values = block_parts(payload)
    raw = b"\x00" + struct.pack(f"<{rows + 1}H", *offsets) + data
    dictionary = b"\x01" + encode_strings(values)
    mode = 1 if len(dictionary) < len(raw) else 0
    if forced_mode is not None:
        mode = forced_mode
    chosen = dictionary if mode else raw
    return header + nulls + bytes((mode,)) + chosen[1:]


def typed_dictionary_page(schema_bytes, payloads, columns, forced_modes=None):
    forced_modes = forced_modes or {}
    table_id = struct.unpack_from("<Q", schema_bytes, 16)[0]
    revision = struct.unpack_from("<Q", schema_bytes, 8)[0]
    rows = struct.unpack_from("<Q", payloads[0], 24)[0]
    body = bytearray(struct.pack("<6Q", PAGE2_MAGIC, table_id, revision,
                                 fnv64(schema_bytes), len(columns), rows))
    for payload, (column_id, kind, _, _) in zip(payloads, columns, strict=True):
        block = typed_dictionary_block(payload, kind, forced_modes.get(column_id))
        body.extend(struct.pack("<Q", len(block)))
        body.extend(block)
    return bytes(body) + struct.pack("<Q", fnv64(body))


def reseal(data):
    body = bytes(data[:-8])
    return body + struct.pack("<Q", fnv64(body))


def equality(values, needle):
    words = [0, 0, 0, 0]
    count = 0
    for row, value in enumerate(values):
        if value is not None and value == needle:
            words[row // 64] |= 1 << (row % 64)
            count += 1
    return struct.pack("<5Q", count, *words)


def range_reply(values, lower, upper):
    words = [0, 0, 0, 0]
    count = 0
    for row, value in enumerate(values):
        if value is not None and lower <= value <= upper:
            words[row // 64] |= 1 << (row % 64)
            count += 1
    return struct.pack("<5Q", count, *words)


def typed_payloads():
    rows = 4
    table_id, revision = 0x1020304050607080, 2
    return [
        value_payload(table_id, revision, 1, rows, b"\x00", struct.pack("<4Q", 0, 7, 99, 41)),
        value_payload(table_id, revision, 2, rows, b"\x01", b"samesame", (0, 0, 0, 4, 8)),
        # Three one-byte dictionary values have an encoded-size tie with
        # compact offsets, so canonical mode must remain raw (mode 0).
        value_payload(table_id, revision, 3, rows, b"\x00", b"\xff\xff\x00\x01", (0, 1, 2, 3, 4)),
        value_payload(table_id, revision, 4, rows, b"\x06", struct.pack("<4Q", 100, 0, 0, 2**64 - 1)),
    ]


@unittest.skipUnless(__name__ == "__main__", "needs catalog and typed-page native tools")
class TypedDictionary(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cb-typed-dictionary-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.seed(self.root)
        self.schema = evolved()
        self.columns = [(1, U64, False, "account"), (2, UTF8, True, "label"),
                        (3, BYTES, True, "payload"), (4, U64, True, "score")]
        self.page_path = self.root / "PAGE"

    def seed(self, root):
        first = request(catalog_tool, root, "put", initial())
        self.assertEqual(first.returncode, 0, first.stderr[:240])
        second = request(catalog_tool, root, "add", evolved())
        self.assertEqual(second.returncode, 0, second.stderr[:240])

    def call(self, root, request_bytes, expected=None):
        result = subprocess.run([typed_page], cwd=root, input=request_bytes,
                                capture_output=True, timeout=30)
        if expected is None:
            self.assertNotEqual(result.returncode, 0, result.stderr[:240])
            self.assertEqual(result.stdout, b"")
        else:
            self.assertEqual(result.returncode, 0, result.stderr[:240])
            self.assertEqual(result.stdout, expected)
        return result

    def write(self, payloads, command=b"dict\n", success=True):
        return self.call(self.root, command + framed(payloads), b"" if success else None)

    def check_reads(self, root, payloads):
        self.call(root, b"get\n", framed(payloads))
        for column, payload in enumerate(payloads, 1):
            self.call(root, b"col\n" + struct.pack("<Q", column), payload)
        numeric = struct.unpack("<4Q", payloads[0][33:65])
        self.call(root, b"range\n" + struct.pack("<3Q", 1, 7, 41), range_reply(numeric, 7, 41))

    def check_eq(self, root, column, values, needle):
        self.call(root, b"eq\n" + struct.pack("<Q", column) + needle, equality(values, needle))

    def test_reads_and_equality_work_for_both_page_versions(self):
        rows, _, _, payloads = frame_rows()
        legacy = self.root / "legacy"
        legacy.mkdir()
        self.seed(legacy)
        result = subprocess.run([typed_page], cwd=legacy, input=b"put\n" + framed(payloads),
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr[:240])
        self.assertEqual((legacy / "PAGE").read_bytes(), page_bytes(self.schema, payloads, self.columns))
        self.check_reads(legacy, payloads)
        self.check_eq(legacy, 2, [None, b"", "π".encode(), b"cat07"], b"")
        self.check_eq(legacy, 3, [b"\x00\xff", None, b"", b"\x7f"], b"\x00\xff")

        values = typed_payloads()
        expected = typed_dictionary_page(self.schema, values, self.columns)
        self.write(values)
        self.assertEqual(self.page_path.read_bytes(), expected)
        self.check_reads(self.root, values)
        self.check_eq(self.root, 2, [None, b"", b"same", b"same"], b"")
        self.check_eq(self.root, 2, [None, b"", b"same", b"same"], b"same")
        self.check_eq(self.root, 3, [b"\xff", b"\xff", b"\x00", b"\x01"], b"\xff")
        self.call(self.root, b"eq\n" + struct.pack("<Q", 2) + b"\xff")
        self.call(self.root, b"eq\n" + struct.pack("<Q", 3) + bytes(65536))

    def test_exact_retry_immutable_page_modes_and_corruption(self):
        payloads = typed_payloads()
        expected = typed_dictionary_page(self.schema, payloads, self.columns)
        self.write(payloads)
        self.assertEqual(self.page_path.read_bytes(), expected)
        stamp = self.page_path.stat().st_mtime_ns
        self.write(payloads)
        self.assertEqual(self.page_path.stat().st_mtime_ns, stamp)

        blocks = []
        at = 48
        for _ in self.columns:
            size = struct.unpack_from("<Q", expected, at)[0]
            blocks.append(expected[at + 8:at + 8 + size])
            at += 8 + size
        self.assertEqual(blocks[1][33], 1, "low-cardinality UTF8 column should choose dictionary")
        self.assertEqual(blocks[2][33], 0, "strict size tie should choose compact offsets")

        changed = list(payloads)
        changed[0] = value_payload(0x1020304050607080, 2, 1, 4, b"\x00",
                                   struct.pack("<4Q", 0, 7, 99, 42))
        self.write(changed, success=False)
        self.assertEqual(self.page_path.read_bytes(), expected)

        damaged = bytearray(expected)
        damaged[-1] ^= 1
        self.page_path.write_bytes(damaged)
        self.call(self.root, b"get\n")
        self.page_path.write_bytes(expected)

        # Re-sealed but invalid mode and invalid dictionary padding exercise
        # canonical block validation beyond the outer page checksum.
        noncanonical_raw = typed_dictionary_page(self.schema, payloads, self.columns, {2: 0})
        self.assertNotEqual(noncanonical_raw, expected)
        self.page_path.write_bytes(noncanonical_raw)
        self.call(self.root, b"get\n")

        noncanonical_tie_dictionary = typed_dictionary_page(self.schema, payloads,
                                                            self.columns, {3: 1})
        self.page_path.write_bytes(noncanonical_tie_dictionary)
        self.call(self.root, b"get\n")

        bad_mode = bytearray(expected)
        at = 48
        for _ in range(2):
            size = struct.unpack_from("<Q", bad_mode, at)[0]
            at += 8 + size
        bad_mode[at + 8 + 33] = 2
        self.page_path.write_bytes(reseal(bad_mode))
        self.call(self.root, b"get\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    compiler, out = (path.resolve() for path in (args.compiler, args.out))
    typed_page = out / "typed_page/program"
    catalog_tool = out / "catalog_tool/program"
    from unit_report import native_main
    native_main(argv=[__file__])
