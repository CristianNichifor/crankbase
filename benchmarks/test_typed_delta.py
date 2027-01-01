# SPDX-License-Identifier: Apache-2.0
"""Check CBTP0003 mixed typed pages and canonical numeric delta blocks."""

import argparse
from pathlib import Path
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest

from test_catalog import BYTES, U64, UTF8, evolved, fnv64, initial, request
from test_string_dictionary import encode as encode_strings
from test_typed_page import framed, value_payload, page_bytes as legacy_page_bytes
from test_typed_dictionary import typed_dictionary_page

PAGE3_MAGIC = int.from_bytes(b"CBTP0003", "little")
WORD_SEED = 14695981039346656037
WORD_PRIME = 1099511628211
MASK64 = (1 << 64) - 1
TABLE_ID = 0x1020304050607080
REVISION = 2


def word_hash(words):
    value = WORD_SEED
    for word in words:
        value = ((value ^ word) * WORD_PRIME) & MASK64
    return value


def pack_bits(values, width):
    if width == 0:
        return []
    packed = 0
    for row, value in enumerate(values):
        if value >= (1 << width):
            raise ValueError("bitpack input exceeds width")
        packed |= value << (row * width)
    return [(packed >> (64 * at)) & MASK64 for at in range((len(values) * width + 63) // 64)]


def density_words(values):
    rows = len(values)
    low, high = min(values), max(values)
    if high == 0:
        tag, payload = 0, []
    elif low == high and rows > 1:
        tag, payload = 65, [low]
    else:
        tag, payload = 64, list(values)
        best = len(payload)
        runs = []
        for value in values:
            if runs and runs[-1][1] == value:
                runs[-1] = (runs[-1][0] + 1, value)
            else:
                runs.append((1, value))
        run_payload = [word for count, value in runs for word in (count, value)]
        if len(run_payload) < best:
            tag, payload, best = 66, run_payload, len(run_payload)
        width = high.bit_length()
        packed = pack_bits(values, width)
        if len(packed) < best:
            tag, payload, best = width, packed, len(packed)
        if low != 0 and high > low:
            delta_width = (high - low).bit_length()
            framed = [low, *pack_bits([value - low for value in values], delta_width)]
            if len(framed) < best:
                tag, payload = 66 + delta_width, framed
    prefix = [rows << 8 | tag, *payload]
    return [*prefix, word_hash(prefix)]


def delta_words(values):
    if not values:
        raise ValueError("delta blocks must contain rows")
    deltas = [values[row] - values[row - 1] for row in range(1, len(values))]
    if any(delta < 0 for delta in deltas):
        raise ValueError("delta block requires nondecreasing input")
    width = max((value.bit_length() for value in deltas), default=0)
    prefix = [len(values) << 8 | width, values[0], *pack_bits(deltas, width)]
    return [*prefix, word_hash(prefix)]


def payload_parts(payload):
    rows = struct.unpack_from("<Q", payload, 24)[0]
    bitmap_bytes = (rows + 7) // 8
    common = 32 + bitmap_bytes
    nulls = payload[32:common]
    if len(nulls) != bitmap_bytes:
        raise ValueError("truncated value bitmap")
    return rows, bitmap_bytes, common, nulls


def numeric_block(payload, mode=None):
    rows, bitmap_bytes, common, nulls = payload_parts(payload)
    values = struct.unpack_from(f"<{rows}Q", payload, common)
    density = density_words(values)
    chosen_mode = 0
    chosen = density
    monotone = all(values[row] >= values[row - 1] for row in range(1, rows))
    no_nulls = not any(nulls)
    if no_nulls and monotone:
        delta = delta_words(values)
        if len(delta) < len(density):
            chosen_mode, chosen = 1, delta
    if mode is not None:
        chosen_mode = mode
        chosen = delta_words(values) if mode == 1 else density
    return payload[:common] + bytes((chosen_mode,)) + struct.pack(f"<{len(chosen)}Q", *chosen)


def variable_block(payload, kind):
    rows, bitmap_bytes, common, nulls = payload_parts(payload)
    offsets = struct.unpack_from(f"<{rows + 1}Q", payload, common)
    data = payload[common + (rows + 1) * 8:]
    if offsets[-1] != len(data) or any(value > 0xFFFF for value in offsets):
        raise ValueError("text offset outside compact range")
    values = []
    for row in range(rows):
        if nulls[row // 8] & (1 << (row % 8)):
            values.append(None)
        else:
            values.append(data[offsets[row]:offsets[row + 1]])
    direct = struct.pack(f"<{rows + 1}H", *offsets) + data
    dictionary = encode_strings(values)
    mode, body = (1, dictionary) if len(dictionary) < len(direct) else (0, direct)
    return payload[:common] + bytes((mode,)) + body


def packed_page(schema_bytes, payloads, columns, forced_modes=None):
    forced_modes = forced_modes or {}
    table_id = struct.unpack_from("<Q", schema_bytes, 16)[0]
    revision = struct.unpack_from("<Q", schema_bytes, 8)[0]
    rows = struct.unpack_from("<Q", payloads[0], 24)[0]
    body = bytearray(struct.pack("<6Q", PAGE3_MAGIC, table_id, revision,
                                 fnv64(schema_bytes), len(columns), rows))
    for payload, (column_id, kind, _, _) in zip(payloads, columns, strict=True):
        if kind == U64:
            block = numeric_block(payload, forced_modes.get(column_id))
        else:
            block = variable_block(payload, kind)
        body.extend(struct.pack("<Q", len(block)))
        body.extend(block)
    return bytes(body) + struct.pack("<Q", fnv64(body))


def page_blocks(page, count):
    blocks = []
    at = 48
    for _ in range(count):
        length = struct.unpack_from("<Q", page, at)[0]
        at += 8
        blocks.append(page[at:at + length])
        at += length
    if at != len(page) - 8:
        raise ValueError("page block extents do not reach checksum")
    return blocks


def reseal(page):
    body = page[:-8]
    return body + struct.pack("<Q", fnv64(body))


def numeric_payloads(account, scores, score_nulls, label_values, blob_values):
    rows = len(account)
    label_nulls = bytearray((rows + 7) // 8)
    label_offsets = [0]
    label_data = bytearray()
    for row, value in enumerate(label_values):
        if value is None:
            label_nulls[row // 8] |= 1 << (row % 8)
        else:
            label_data.extend(value)
        label_offsets.append(len(label_data))
    blob_nulls = bytearray((rows + 7) // 8)
    blob_offsets = [0]
    blob_data = bytearray()
    for row, value in enumerate(blob_values):
        if value is None:
            blob_nulls[row // 8] |= 1 << (row % 8)
        else:
            blob_data.extend(value)
        blob_offsets.append(len(blob_data))
    return [
        value_payload(TABLE_ID, REVISION, 1, rows, bytes((rows + 7) // 8),
                      struct.pack(f"<{rows}Q", *account)),
        value_payload(TABLE_ID, REVISION, 2, rows, bytes(label_nulls), bytes(label_data), label_offsets),
        value_payload(TABLE_ID, REVISION, 3, rows, bytes(blob_nulls), bytes(blob_data), blob_offsets),
        value_payload(TABLE_ID, REVISION, 4, rows, bytes(score_nulls),
                      struct.pack(f"<{rows}Q", *scores)),
    ]


def range_reply(values, nulls, low, high):
    mask = [0, 0, 0, 0]
    count = 0
    if low <= high:
        for row, value in enumerate(values):
            if not ((nulls[row // 8] >> (row % 8)) & 1) and low <= value <= high:
                mask[row // 64] |= 1 << (row % 64)
                count += 1
    return struct.pack("<5Q", count, *mask)


def equality_reply(values, needle):
    mask = [0, 0, 0, 0]
    count = 0
    for row, value in enumerate(values):
        if value is not None and value == needle:
            mask[row // 64] |= 1 << (row % 64)
            count += 1
    return struct.pack("<5Q", count, *mask)


def fixture(rows=65, *, monotone=True, nullable_score=True):
    base = (1 << 48) + 2000
    if monotone:
        account = [base + row for row in range(rows)]
    else:
        account = [base + ((row * 37) % rows) for row in range(rows)]
    score_nulls = bytearray((rows + 7) // 8)
    scores = []
    for row in range(rows):
        if nullable_score and row % 11 == 0:
            score_nulls[row // 8] |= 1 << (row % 8)
            scores.append(0)
        else:
            scores.append((row * 9) % 31)
    labels = [None if row % 9 == 0 else (b"hot" if row % 4 else b"") for row in range(rows)]
    blobs = [None if row % 13 == 0 else bytes((row & 255, 0)) for row in range(rows)]
    return account, scores, bytes(score_nulls), labels, blobs


@unittest.skipUnless(__name__ == "__main__", "needs catalog_tool and typed_page")
class TypedDelta(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cb-typed-delta-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        first = request(catalog_tool, self.root, "put", initial())
        self.assertEqual(first.returncode, 0, first.stderr[:240])
        second = request(catalog_tool, self.root, "add", evolved())
        self.assertEqual(second.returncode, 0, second.stderr[:240])
        self.page_path = self.root / "PAGE"
        self.columns = [(1, U64, False, "account"), (2, UTF8, True, "label"),
                        (3, BYTES, True, "payload"), (4, U64, True, "score")]

    def typed(self, command, payload=b""):
        return subprocess.run([typed_page], cwd=self.root,
                              input=command.encode("ascii") + b"\n" + payload,
                              capture_output=True, timeout=30)

    def put(self, payloads, command="pack", status=0):
        result = self.typed(command, framed(payloads))
        self.assertEqual(result.returncode, status, result.stderr[:240])
        return result

    def get(self, expected, status=0):
        result = self.typed("get")
        self.assertEqual(result.returncode, status, result.stderr[:240])
        if status == 0:
            self.assertEqual(result.stdout, expected)
        return result

    def assert_range(self, column, values, nulls, low, high, status=0):
        result = self.typed("range", struct.pack("<3Q", column, low, high))
        self.assertEqual(result.returncode, status, result.stderr[:240])
        if status == 0:
            self.assertEqual(result.stdout, range_reply(values, nulls, low, high))
        else:
            self.assertEqual(result.stdout, b"")

    def test_packed_page_exact_bytes_mixed_columns_masks_and_retry(self):
        account, scores, score_nulls, labels, blobs = fixture()
        payloads = numeric_payloads(account, scores, score_nulls, labels, blobs)
        expected = packed_page(evolved(), payloads, self.columns)
        self.put(payloads)
        self.assertEqual(self.page_path.read_bytes(), expected)
        blocks = page_blocks(expected, len(self.columns))
        self.assertEqual(blocks[0][32 + (len(account) + 7) // 8], 1)
        self.assertEqual(blocks[3][32 + (len(scores) + 7) // 8], 0)
        stamp = self.page_path.stat().st_mtime_ns
        self.put(payloads)
        self.assertEqual(self.page_path.stat().st_mtime_ns, stamp)
        self.get(framed(payloads))
        for column, payload in enumerate(payloads, 1):
            result = self.typed("col", struct.pack("<Q", column))
            self.assertEqual((result.returncode, result.stdout), (0, payload))
        for low, high in ((0, MASK64), (account[0], account[63]),
                          (account[64], account[64]), (account[-1] + 1, account[0]),
                          (0, 0)):
            self.assert_range(1, account, bytes((len(account) + 7) // 8), low, high)
        self.assert_range(4, scores, score_nulls, 0, 30)
        self.assert_range(4, scores, score_nulls, 7, 18)
        self.assert_range(4, scores, score_nulls, 18, 7)
        result = self.typed("eq", struct.pack("<Q", 2) + b"hot")
        self.assertEqual(result.returncode, 0, result.stderr[:240])
        self.assertEqual(result.stdout, equality_reply(labels, b"hot"))
        changed = list(payloads)
        changed[0] = value_payload(TABLE_ID, REVISION, 1, len(account), bytes((len(account) + 7) // 8),
                                   struct.pack(f"<{len(account)}Q", *(account[:-1] + [account[-1] + 99])))
        self.put(changed, status=1)
        self.assertEqual(self.page_path.read_bytes(), expected)

    def test_numeric_mode_choice_nonmonotone_nulls_and_tie(self):
        # A nonmonotone account uses density mode; nullable numeric score is
        # forced to density even though its non-NULL values are mostly sorted.
        account, scores, nulls, labels, blobs = fixture(monotone=False)
        payloads = numeric_payloads(account, scores, nulls, labels, blobs)
        self.page_path.unlink(missing_ok=True)
        self.put(payloads)
        blocks = page_blocks(self.page_path.read_bytes(), 4)
        self.assertEqual(blocks[0][32 + 9], 0)
        self.assertEqual(blocks[3][32 + 9], 0)

        # Equal constants are monotone but delta and density encodings tie;
        # canonical selection must keep density mode zero.
        rows = 65
        account = [77] * rows
        scores = [77] * rows
        no_nulls = bytes((rows + 7) // 8)
        labels = [b"x"] * rows
        blobs = [b"y"] * rows
        payloads = numeric_payloads(account, scores, no_nulls, labels, blobs)
        self.page_path.unlink(missing_ok=True)
        self.put(payloads)
        blocks = page_blocks(self.page_path.read_bytes(), 4)
        self.assertEqual(blocks[0][32 + 9], 0)
        forced_tie_delta = packed_page(evolved(), payloads, self.columns, {1: 1})
        self.page_path.write_bytes(forced_tie_delta)
        self.get(b"", status=1)

    def test_canonical_rejection_corrupt_page_and_old_page_versions(self):
        account, scores, nulls, labels, blobs = fixture()
        payloads = numeric_payloads(account, scores, nulls, labels, blobs)
        expected = packed_page(evolved(), payloads, self.columns)
        blocks = page_blocks(expected, 4)
        self.assertEqual(blocks[0][32 + 9], 1)

        # A valid standard density representation is noncanonical when the
        # smaller delta representation is permitted and selected.
        forced_density = packed_page(evolved(), payloads, self.columns, {1: 0})
        self.page_path.write_bytes(forced_density)
        self.get(b"", status=1)
        self.assert_range(1, account, bytes((len(account) + 7) // 8), 0, MASK64, status=1)

        # Delta mode is forbidden when any null is present, even if a vector
        # of its zero-filled physical slots would otherwise compress.
        nullable_values = [0] + list(range(1, len(scores)))
        null_payloads = numeric_payloads(account, nullable_values, b"\x01" + bytes(8), labels, blobs)
        null_delta = packed_page(evolved(), null_payloads, self.columns, {4: 1})
        self.page_path.write_bytes(null_delta)
        self.get(b"", status=1)

        # A resealed extent may contain the four identity words but no bitmap.
        short = bytearray(expected[:48] + struct.pack("<Q", 32) + blocks[0][:32]
                          + expected[56 + len(blocks[0]):])
        self.page_path.write_bytes(reseal(short))
        self.assert_range(1, account, bytes(9), 0, MASK64, status=1)

        # Checksum-covered corruption and inner mode corruption are refused.
        self.page_path.write_bytes(expected)
        damaged = bytearray(expected)
        damaged[-1] ^= 1
        self.page_path.write_bytes(damaged)
        self.get(b"", status=1)
        self.page_path.write_bytes(expected)
        first = bytearray(expected)
        first[56 + 32 + 9] = 9
        self.page_path.write_bytes(reseal(first))
        self.get(b"", status=1)

        # The reader continues to accept the historical density and dictionary
        # page versions produced by their previous canonical writers.
        self.page_path.write_bytes(legacy_page_bytes(evolved(), payloads, self.columns))
        self.get(framed(payloads))
        self.assert_range(1, account, bytes((len(account) + 7) // 8), account[0], account[-1])
        self.page_path.write_bytes(typed_dictionary_page(evolved(), payloads, self.columns))
        self.get(framed(payloads))
        self.assert_range(4, scores, nulls, 0, MASK64)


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
