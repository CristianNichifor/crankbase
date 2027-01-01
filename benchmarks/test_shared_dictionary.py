# SPDX-License-Identifier: Apache-2.0
"""Check shared immutable byte dictionaries and exact multi-page storage costs."""

import argparse
from pathlib import Path
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest

from test_catalog import fnv64
from test_string_dictionary import encode as local_encode

PAGE_HEADER = struct.Struct("<4sQQQQH")
REQUEST_HEADER = struct.Struct("<QQQI")
MASK64 = (1 << 64) - 1


def dictionary_blob(values):
    unique = []
    seen = set()
    for value in values:
        if value is not None and value not in seen:
            seen.add(value)
            unique.append(value)
    if len(unique) > 256:
        raise ValueError("shared dictionary is over its 256-entry bound")
    offsets = [0]
    data = bytearray()
    for value in unique:
        data.extend(value)
        offsets.append(len(data))
    if len(data) > 65535:
        raise ValueError("shared dictionary data is over its u16 bound")
    return struct.pack("<H", len(unique)) + struct.pack(f"<{len(offsets)}H", *offsets) + bytes(data)


def dictionary_values(blob):
    count = struct.unpack_from("<H", blob)[0]
    offsets = struct.unpack_from(f"<{count + 1}H", blob, 2)
    data = blob[2 + 2 * (count + 1):]
    if not offsets or offsets[0] != 0 or offsets[-1] != len(data):
        raise ValueError("bad dictionary extent")
    if any(left > right for left, right in zip(offsets, offsets[1:])):
        raise ValueError("bad dictionary order")
    return [data[offsets[i]:offsets[i + 1]] for i in range(count)]


def source(values):
    rows = len(values)
    nulls = bytearray((rows + 7) // 8)
    for row, value in enumerate(values):
        if value is None:
            nulls[row // 8] |= 1 << (row % 8)
    return struct.pack("<Q", rows) + bytes(nulls) + local_encode(values)


def packed_codes(values, blob):
    entries = dictionary_values(blob)
    positions = {value: index for index, value in enumerate(entries)}
    width = max(len(entries) - 1, 0).bit_length()
    output = bytearray((len(values) * width + 7) // 8)
    nulls = bytearray((len(values) + 7) // 8)
    for row, value in enumerate(values):
        if value is None:
            nulls[row // 8] |= 1 << (row % 8)
            code = 0
        else:
            code = positions[value]
        for bit in range(width):
            at = row * width + bit
            output[at // 8] |= ((code >> bit) & 1) << (at % 8)
    return bytes(nulls), bytes(output)


def page_bytes(table, column, generation, blob, values):
    nulls, codes = packed_codes(values, blob)
    prefix = PAGE_HEADER.pack(b"CSD1", table, column, generation, fnv64(blob), len(values))
    body = prefix + nulls + codes
    return body + struct.pack("<Q", fnv64(body))


def request(command, table, column, generation, blob, remainder=b""):
    return (command + REQUEST_HEADER.pack(table, column, generation, len(blob)) + blob + remainder)


def encode_request(table, column, generation, blob, values):
    return request(b"E", table, column, generation, blob, source(values))


def decode_request(table, column, generation, blob, page):
    return request(b"D", table, column, generation, blob, page)


def query_request(table, column, generation, blob, needle, page):
    return request(b"Q", table, column, generation, blob,
                   struct.pack("<Q", len(needle)) + needle + page)


def equality(values, needle):
    mask = [0, 0, 0, 0]
    count = 0
    for row, value in enumerate(values):
        if value is not None and value == needle:
            mask[row // 64] |= 1 << (row % 64)
            count += 1
    return struct.pack("<5Q", count, *mask)


def reseal(page):
    body = bytes(page[:-8])
    return body + struct.pack("<Q", fnv64(body))


@unittest.skipUnless(__name__ == "__main__", "needs native shared dictionary tool")
class SharedDictionary(unittest.TestCase):
    def run_tool(self, payload, expected=None):
        result = subprocess.run([str(binary)], input=payload, capture_output=True, timeout=30)
        if expected is None:
            self.assertNotEqual(result.returncode, 0, result.stderr[:240])
            self.assertEqual(result.stdout, b"")
        else:
            self.assertEqual(result.returncode, 0, result.stderr[:240])
            self.assertEqual(result.stdout, expected)
        return result

    def test_exact_page_bytes_nulls_reordering_queries_and_decode(self):
        table, column, generation = 0x1122334455667788, 9, 17
        values = [b"pear", None, b"apple", b"pear", b"", b"apple"]
        blob = dictionary_blob(values)
        # The global dictionary may be supplied in a different order than
        # first appearance in a page; page codes follow the supplied order.
        reordered = dictionary_blob([b"", b"apple", b"pear"])
        expected = page_bytes(table, column, generation, reordered, values)
        encoded = self.run_tool(encode_request(table, column, generation, reordered, values), expected)
        self.assertEqual(struct.unpack_from("<4sQQQQH", encoded.stdout),
                         (b"CSD1", table, column, generation, fnv64(reordered), len(values)))
        self.assertNotEqual(blob, reordered)

        self.run_tool(query_request(table, column, generation, reordered, b"pear", expected),
                      equality(values, b"pear"))
        self.run_tool(query_request(table, column, generation, reordered, b"", expected),
                      equality(values, b""))
        self.run_tool(query_request(table, column, generation, reordered, b"missing", expected),
                      equality(values, b"missing"))
        self.run_tool(decode_request(table, column, generation, reordered, expected), source(values))

    def test_all_null_empty_dictionary_and_unknown_entry(self):
        table, column, generation = 7, 0, 1
        values = [None] * 11
        empty_blob = dictionary_blob(values)
        self.assertEqual(dictionary_values(empty_blob), [])
        expected = page_bytes(table, column, generation, empty_blob, values)
        actual = self.run_tool(encode_request(table, column, generation, empty_blob, values), expected)
        self.assertEqual(len(actual.stdout), PAGE_HEADER.size + 2 + 8)
        self.run_tool(query_request(table, column, generation, empty_blob, b"", expected),
                      equality(values, b""))
        self.run_tool(decode_request(table, column, generation, empty_blob, expected), source(values))

        with_empty = [None, b"", b"x", b""]
        blob = dictionary_blob([b"x", b""])
        local_page = page_bytes(table, column, generation, blob, with_empty)
        self.run_tool(encode_request(table, column, generation, blob, with_empty), local_page)
        self.run_tool(query_request(table, column, generation, blob, b"", local_page),
                      equality(with_empty, b""))
        absent = request(b"E", table, column, generation, dictionary_blob([b"x"]), source(with_empty))
        self.run_tool(absent)

    def test_identity_checksum_dictionary_and_code_corruption(self):
        table, column, generation = 33, 5, 2
        values = [None, b"long", b"long", b"x", b"long"]
        blob = dictionary_blob(values)
        good = page_bytes(table, column, generation, blob, values)
        self.run_tool(encode_request(table, column, generation, blob, values), good)

        for wrong in (
            (table + 1, column, generation, blob),
            (table, column + 1, generation, blob),
            (table, column, generation + 1, blob),
            (table, column, generation, dictionary_blob([b"x", b"long"])),
        ):
            self.run_tool(decode_request(*wrong, good))
            self.run_tool(query_request(*wrong, b"long", good))

        corrupted = bytearray(good)
        corrupted[-1] ^= 0x80
        self.run_tool(decode_request(table, column, generation, blob, bytes(corrupted)))

        # Null rows must carry code zero; the bitmap still controls NULL-vs-empty.
        null_code = bytearray(good)
        null_code[PAGE_HEADER.size + 1] |= 1
        self.run_tool(decode_request(table, column, generation, blob, reseal(null_code)))

        # This page has five rows, two dictionary entries, and three used code
        # bits in its final byte. Nonzero high padding remains noncanonical.
        padded = bytearray(good)
        padded[-9] |= 0x80
        self.run_tool(query_request(table, column, generation, blob, b"long", reseal(padded)))

        malformed_blob = struct.pack("<4H", 2, 0, 4, 3) + b"long"
        self.run_tool(decode_request(table, column, generation, malformed_blob, good))

    def test_shared_storage_accounting_crossover_and_negative_case(self):
        table, column = 101, 3
        entries = [b"A" * 80, b"B" * 80]
        blob = dictionary_blob(entries)
        pages = [[entries[row % 2] for row in range(256)] for _ in range(2)]
        shared_pages = []
        for values in pages:
            request = encode_request(table, column, 1, blob, values)
            expected = page_bytes(table, column, 1, blob, values)
            shared_pages.append(self.run_tool(request, expected).stdout)
        local_cost = sum((len(values) + 7) // 8 + len(local_encode(values)) for values in pages)
        shared_cost = len(blob) + sum(map(len, shared_pages))
        self.assertEqual(len(blob), 168)
        self.assertEqual([len(page) for page in shared_pages], [110, 110])
        self.assertEqual(local_cost, 464)
        self.assertEqual(shared_cost, 388)
        self.assertLess(shared_cost, local_cost)

        # One page cannot amortize the shared identity and checksum overhead.
        one_local = ((256 + 7) // 8) + len(local_encode(pages[0]))
        one_shared = len(blob) + len(page_bytes(table, column, 1, blob, pages[0]))
        self.assertGreater(one_shared, one_local)

        # A global dictionary with unrelated unused entries is a negative case:
        # each page uses one long value, so local dictionaries are cheaper.
        global_values = [bytes((65 + i,)) * 80 for i in range(4)]
        broad_blob = dictionary_blob(global_values)
        disjoint = [[global_values[index]] * 256 for index in (0, 1)]
        per_page = sum(32 + len(local_encode(values)) for values in disjoint)
        shared = len(broad_blob) + sum(len(self.run_tool(
            encode_request(table, column, 1, broad_blob, values),
            page_bytes(table, column, 1, broad_blob, values)).stdout) for values in disjoint)
        self.assertGreater(shared, per_page)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    compiler, out = (path.resolve() for path in (args.compiler, args.out))
    binary = out / "shared_dictionary_tool/program"
    from unit_report import native_main
    native_main(argv=[__file__])
