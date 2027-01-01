# SPDX-License-Identifier: Apache-2.0
"""Independent greedy-symbol codec and substring-query oracle."""

import argparse
from pathlib import Path
import struct
import subprocess
import unittest

MAX_VALUE_BYTES = 65535
ESCAPE = 255


def dictionary_bytes(tokens):
    if len(tokens) > 254:
        raise ValueError("symbol table has too many entries")
    result = bytearray((len(tokens),))
    if len(set(tokens)) != len(tokens):
        raise ValueError("symbol tokens must be unique")
    for token in tokens:
        if not 2 <= len(token) <= 8:
            raise ValueError("symbol length outside 2..8")
        result.append(len(token))
        result.extend(token)
    return bytes(result)


def encode(data, tokens):
    output = bytearray()
    at = 0
    while at < len(data):
        match_id = None
        match_length = 0
        for symbol_id, token in enumerate(tokens):
            if len(token) > match_length and data.startswith(token, at):
                match_id = symbol_id
                match_length = len(token)
        if match_id is None:
            output.extend((ESCAPE, data[at]))
            at += 1
        else:
            output.append(match_id)
            at += match_length
    return bytes(output)


def decode(encoded, tokens):
    result = bytearray()
    at = 0
    while at < len(encoded):
        code = encoded[at]
        at += 1
        if code == ESCAPE:
            if at >= len(encoded):
                raise ValueError("truncated literal escape")
            result.append(encoded[at])
            at += 1
        elif code < len(tokens):
            result.extend(tokens[code])
        else:
            raise ValueError("invalid symbol code")
        if len(result) > MAX_VALUE_BYTES:
            raise ValueError("decoded value exceeds limit")
    if encode(bytes(result), tokens) != encoded:
        raise ValueError("encoded stream is not greedy canonical form")
    return bytes(result)


def request(command, tokens, data, needle=None):
    raw = bytearray(command)
    raw.extend(dictionary_bytes(tokens))
    raw.extend(struct.pack("<I", len(data)))
    raw.extend(data)
    if command == b"Q":
        if needle is None or len(needle) > 256:
            raise ValueError("query needle must have at most 256 bytes")
        raw.extend(struct.pack("<H", len(needle)))
        raw.extend(needle)
    return bytes(raw)


def expected_query(encoded, tokens, needle):
    decoded = decode(encoded, tokens)
    return b"\x01" if needle in decoded else b"\x00"


@unittest.skipUnless(__name__ == "__main__", "needs native symbol_table_tool")
class SymbolTable(unittest.TestCase):
    def run_tool(self, payload, expected=None):
        result = subprocess.run([symbol_tool], input=payload, capture_output=True, timeout=30)
        if expected is None:
            self.assertNotEqual(result.returncode, 0, result.stderr[:240])
            self.assertEqual(result.stdout, b"")
        else:
            self.assertEqual(result.returncode, 0, result.stderr[:240])
            self.assertEqual(result.stdout, expected)
        return result.stdout

    def check(self, tokens, data, needles):
        table = dictionary_bytes(tokens)
        packed = encode(data, tokens)
        self.assertEqual(self.run_tool(request(b"E", tokens, data), packed), packed)
        self.assertEqual(self.run_tool(request(b"D", tokens, packed), data), data)
        for needle in needles:
            with self.subTest(needle=needle):
                self.assertEqual(self.run_tool(request(b"Q", tokens, packed, needle),
                                               expected_query(packed, tokens, needle)),
                                 expected_query(packed, tokens, needle))
        return packed, table

    def test_longest_overlap_roundtrip_and_substrings_across_symbol_boundaries(self):
        tokens = [b"abc", b"abcd", b"bcd", b"bc"]
        data = b"abcdabcxabcda"
        packed, _ = self.check(tokens, data,
                               [b"abcd", b"bc", b"cd", b"cx", b"da", b"bcda",
                                b"ABC", b"", b"not present"])
        self.assertEqual(packed, bytes((1, 0, ESCAPE, ord("x"), 1, ESCAPE, ord("a"))))

        # A non-greedy stream expands to the same bytes but is rejected by D
        # and Q, including an empty needle that would otherwise always match.
        nongreedy = bytes((0, ESCAPE, ord("d")))
        self.run_tool(request(b"D", tokens, nongreedy))
        self.run_tool(request(b"Q", tokens, nongreedy, b""))

    def test_dictionary_costs_empty_values_and_expansion(self):
        tokens = [b"ab", b"abcd"]
        repeated = b"ab" * 200
        packed, table = self.check(tokens, repeated, [b"ab", b"ba", b"", b"AB"])
        self.assertEqual(len(packed), 200)
        self.assertLess(len(table) + len(packed), len(repeated))

        literals = bytes(range(32))
        expanded, table = self.check(tokens, literals, [b"", b"\x1f", b"\x1f\x00"])
        self.assertEqual(len(expanded), 2 * len(literals))
        self.assertGreater(len(table) + len(expanded), len(literals))

        empty, empty_table = self.check([], b"", [b"", b"a"])
        self.assertEqual(empty, b"")
        self.assertEqual(empty_table, b"\x00")
        self.assertEqual(self.run_tool(request(b"E", [], b"abc"), b"\xffa\xffb\xffc"), b"\xffa\xffb\xffc")
        self.assertEqual(self.run_tool(request(b"D", [], b""), b""), b"")

    def test_binary_tokens_escape_bytes_and_maximum_roundtrip(self):
        tokens = [b"\x00\xff", b"\xff\x00\xff", b"\xff\xff"]
        data = b"\x00\xff\xff\x00\xff\xff\xff\xff\x01"
        self.check(tokens, data, [b"\xff", b"\xff\x00", b"\x00\xff\xff",
                                  b"\xff\xff\x01", b"\x00", b""])

        # Every literal 0xff escapes to two encoded bytes. This reaches the
        # accepted maximum raw and encoded lengths exactly.
        long_data = b"\xff" * MAX_VALUE_BYTES
        long_encoded, _ = self.check([b"\xff\x00"], long_data, [b"\xff", b"\xff\xff", b""])
        self.assertEqual(len(long_encoded), 2 * MAX_VALUE_BYTES)

    def test_invalid_tables_lengths_codes_escapes_and_noncanonical_queries(self):
        good_tokens = [b"abc", b"abcd"]
        invalid_requests = [
            b"", b"X", b"E\xff",                      # missing/invalid command or count
            b"E\x01\x01a",                             # short token
            b"E\x01\x09abcdefghx",                    # token longer than eight
            b"E\x02\x02ab\x02ab",                    # duplicate tokens
            b"E\x01\x04abc",                          # truncated token
            b"E\x01\x02ab",                            # missing u32 length
            request(b"E", [], b"x")[:-1],              # truncated input payload
            request(b"E", [], b"") + b"x",            # trailing bytes
            request(b"E", [], b"x" * (MAX_VALUE_BYTES + 1)),
        ]
        for raw in invalid_requests:
            with self.subTest(request=raw[:16]):
                self.run_tool(raw)

        for encoded in (b"\xff", b"\x02", b"\xfe"):
            with self.subTest(encoded=encoded):
                self.run_tool(request(b"D", good_tokens, encoded))
                self.run_tool(request(b"Q", good_tokens, encoded, b""))

        # The longest token is `abcd`. Encoding it as `abc` + escaped `d`
        # is structurally decodable but violates greedy canonical selection.
        noncanonical = bytes((0, ESCAPE, ord("d")))
        self.run_tool(request(b"D", good_tokens, noncanonical))
        self.run_tool(request(b"Q", good_tokens, noncanonical, b"d"))

        too_long_decode = bytes((0,)) * 8192  # 65,536 decoded bytes from 8-byte tokens
        self.run_tool(request(b"D", [b"12345678"], too_long_decode))
        self.run_tool(request(b"Q", [b"12345678"], too_long_decode, b""))
        self.run_tool(b"Q" + dictionary_bytes(good_tokens) + struct.pack("<I", 0) +
                      struct.pack("<H", 257) + bytes(257))


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    compiler, out = (path.resolve() for path in (args.compiler, args.out))
    symbol_tool = out / "symbol_table_tool/program"
    native_main(argv=[__file__])
