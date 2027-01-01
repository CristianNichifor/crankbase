# SPDX-License-Identifier: Apache-2.0
"""Independent CBCAT byte oracle and native publish/reopen tests."""

import argparse
import os
from pathlib import Path
import signal
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest


MAGIC = b"CBCAT"
U64, UTF8, BYTES = 1, 2, 3


def fnv64(data):
    value = 0xCBF29CE484222325
    for byte in data:
        value = ((value ^ byte) * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
    return value


def catalog(revision, columns, *, table_id=0x1020304050607080, table="events"):
    name = table.encode("utf-8")
    body = bytearray(MAGIC + struct.pack("<H B Q Q B", 1, 0, revision, table_id, len(name)))
    body.extend(name)
    body.append(len(columns))
    for col_id, kind, nullable, col_name in columns:
        encoded = col_name.encode("utf-8")
        body.extend(struct.pack("<Q B B B", col_id, kind, int(nullable), len(encoded)))
        body.extend(encoded)
    return bytes(body) + struct.pack("<Q", fnv64(body))


def initial():
    return catalog(1, [(1, U64, False, "account"), (2, UTF8, True, "label")])


def evolved():
    return catalog(2, [(1, U64, False, "account"), (2, UTF8, True, "label"),
                      (3, BYTES, True, "payload"), (4, U64, True, "score")])


def value_request(table_id, revision, column_id, nulls, data, *, offsets=(), rows=3):
    prefix = struct.pack("<4Q", table_id, revision, column_id, rows)
    bitmap = bytes(nulls)
    encoded_offsets = b"".join(struct.pack("<Q", value) for value in offsets)
    return prefix + bitmap + encoded_offsets + bytes(data)


def corrupt(data, at):
    changed = bytearray(data)
    changed[at] ^= 0x80
    return bytes(changed)


def build(compiler, source, out):
    compiler = compiler / "crank" if compiler.is_dir() else compiler
    out.mkdir(parents=True, exist_ok=True)
    subprocess.run([str(compiler), "build", str(source), "--target", "native", "--release",
                    "--memory-limit", "8MiB", "-o", str(out / "catalog_tool")],
                   stdout=subprocess.DEVNULL, timeout=180, check=True)
    subprocess.run(["clang", "-std=gnu11", "-O1", str(out / "catalog_tool" / "module.c"),
                    str(Path(__file__).with_name("catalog_gate.c")), "-Wl,--wrap=renameat", "-Wl,--wrap=fsync",
                    "-lm", "-o", str(out / "catalog_gate")], timeout=120, check=True)


def request(program, root, command, payload=b"", *, fault=""):
    return subprocess.run([str(program)], cwd=root, input=command.encode("ascii") + b"\n" + payload,
                          capture_output=True, timeout=30,
                          env={**os.environ, "CB_CATALOG_FAULT": fault})


@unittest.skipUnless(__name__ == "__main__", "needs native catalog publisher")
class Catalog(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cb-catalog-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = self.root / "store"
        self.store.mkdir()
        self.path = self.store / "CATALOG"
        self.lock = self.store / "CATALOG.LOCK"

    def put(self, raw, expected=0, program=None):
        result = request(program or tool, self.store, "put", raw)
        self.assertEqual(result.returncode, expected, result.stderr[:240])
        return result

    def show(self, raw, expected=0, program=None):
        result = request(program or tool, self.store, "show")
        self.assertEqual(result.returncode, expected, result.stderr[:240])
        if expected == 0:
            self.assertEqual(result.stdout, raw)

    def add(self, raw, expected=0, program=None, fault=""):
        result = request(program or tool, self.store, "add", raw, fault=fault)
        self.assertEqual(result.returncode, expected, result.stderr[:240])
        return result

    def test_creation_bounds_and_writer_exclusion(self):
        self.show(b"", expected=1)
        self.add(evolved(), expected=1)
        self.put(evolved(), expected=1)
        self.assertFalse(self.path.exists())
        self.lock.touch()
        self.put(initial(), expected=1)
        self.assertTrue(self.lock.exists())
        self.assertFalse(self.path.exists())
        self.lock.unlink()
        columns = [(i + 1, BYTES, True, f"{i:063}") for i in range(64)]
        for invalid in [catalog(1, []), catalog(1, columns + [(65, BYTES, True, "extra")]),
                        catalog(1, columns, table_id=0), catalog(1, columns, table="t" * 64),
                        catalog(1, columns, table="a\0b"),
                        catalog(1, [(1, U64, False, "dup"), (2, U64, False, "dup")]),
                        catalog(1, [(1, U64, False, "a"), (1, U64, False, "b")])]:
            self.put(invalid, expected=1)
            self.assertFalse(self.path.exists())
        largest = catalog(1, columns, table="t" * 63)
        self.put(largest)
        self.put(largest)
        self.show(largest)

    def test_value_bounds_and_utf8_scalar_split(self):
        self.put(initial())
        table = 0x1020304050607080
        data = "π".encode()
        # The concatenation is valid UTF-8 but neither individual value is.
        split = value_request(table, 1, 2, b"\0", data, offsets=(0, 1, 2), rows=2)
        self.assertEqual(request(tool, self.store, "values", split).returncode, 1)
        for size in (65535, 65536):
            raw = value_request(table, 1, 2, bytes(32), b"x" * size,
                                offsets=[0] * 256 + [size], rows=256)
            with self.subTest(size=size):
                result = request(tool, self.store, "values", raw)
                self.assertEqual(result.returncode, int(size > 65535), result.stderr[:240])
        for rows in (0, 257, 2**64 - 1):
            raw = value_request(table, 1, 1, b"", b"", rows=rows)
            self.assertEqual(request(tool, self.store, "values", raw).returncode, 1)

    def test_roundtrip_versioned_additive_catalog_and_exact_retry(self):
        first, next_version = initial(), evolved()
        self.put(first)
        self.show(first)
        self.add(next_version)
        self.show(next_version)
        before = self.path.read_bytes()
        stamp = self.path.stat().st_mtime_ns
        self.add(next_version)
        self.show(next_version)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.path.stat().st_mtime_ns, stamp, "exact retry republished catalog")

    def test_malformed_catalog_bytes_are_rejected_without_replacing_current(self):
        first = initial()
        self.put(first)
        bad = [b"", first[:-1], first + b"x", corrupt(first, 0), corrupt(first, len(first) - 1)]
        # Valid checksum around unsupported version, reserved bit, invalid type,
        # invalid nullable flag and invalid UTF-8 name must all fail decoding.
        for mutate in (
            lambda b: b[:5] + struct.pack("<H", 2) + b[7:],
            lambda b: b[:7] + b"\x01" + b[8:],
            lambda b: b[:40] + bytes([99]) + b[41:],
            lambda b: b[:41] + bytes([2]) + b[42:],
            lambda b: b[:25] + b"\xff" + b[26:],
        ):
            body = bytearray(mutate(first)[:-8])
            bad.append(bytes(body) + struct.pack("<Q", fnv64(body)))
        for value in bad:
            with self.subTest(value=value[:16]):
                # Exercise the decoder on disk too. A rejected second put
                # alone could simply be an existing-catalog conflict.
                self.path.write_bytes(value)
                self.show(b"", expected=1)
                self.add(evolved(), expected=1)
                self.assertEqual(self.path.read_bytes(), value)
                self.path.write_bytes(first)
                result = self.put(value, expected=1)
                self.assertEqual(result.stdout, b"")
                self.show(first)

    def test_add_requires_exact_revision_step_and_additive_schema(self):
        first = initial()
        self.put(first)
        for bad in (
            catalog(3, [(1, U64, False, "account"), (2, UTF8, True, "label"),
                        (3, BYTES, True, "payload")]),
            catalog(2, [(1, U64, False, "account")]),
            catalog(2, [(1, U64, False, "account"), (2, UTF8, True, "label")]),
            catalog(2, [(1, U64, False, "changed"), (2, UTF8, True, "label"),
                        (3, BYTES, True, "payload")]),
            catalog(2, [(1, U64, False, "account"), (2, BYTES, True, "label"),
                        (3, BYTES, True, "payload")]),
            catalog(2, [(1, U64, False, "account"), (2, UTF8, False, "label")]),
            catalog(2, [(1, U64, False, "account"), (2, UTF8, True, "label"),
                        (3, BYTES, True, "payload")], table_id=9),
        ):
            with self.subTest(candidate=bad):
                self.add(bad, expected=1)
                self.show(first)

    def test_nullable_typed_values_and_schema_binding(self):
        first, next_version = initial(), evolved()
        self.put(first)
        # U64 null slots must be zero; a zero value without a null bit remains
        # distinguishable from null. Variable fields distinguish null/empty by bitmap.
        self.add(next_version)
        table_id = 0x1020304050607080
        u64_data = struct.pack("<3Q", 7, 0, 2**64 - 1)
        u64_nulls = b"\x02"
        self.assertEqual(request(tool, self.store, "values",
                                 value_request(table_id, 2, 4, u64_nulls, u64_data)).returncode, 0)
        variable_nulls = b"\x01"
        offsets = (0, 0, 0, 2)
        self.assertEqual(request(tool, self.store, "values",
                                 value_request(table_id, 2, 2, variable_nulls, b"\xc3\xa9",
                                               offsets=offsets)).returncode, 0)
        self.assertEqual(request(tool, self.store, "values",
                                 value_request(table_id, 2, 3, variable_nulls, b"\x00\xff",
                                               offsets=offsets)).returncode, 0)
        bad_values = (
            # Wrong revision/table/column must not validate against a different schema.
            value_request(table_id, 1, 4, u64_nulls, u64_data),
            value_request(table_id + 1, 2, 4, u64_nulls, u64_data),
            value_request(table_id, 2, 99, u64_nulls, u64_data),
            # Non-nullable account has a null bit; null numeric slot is nonzero.
            value_request(table_id, 2, 1, b"\x01", struct.pack("<3Q", 0, 1, 2)),
            value_request(table_id, 2, 4, u64_nulls, struct.pack("<3Q", 7, 9, 2**64 - 1)),
            # Invalid UTF-8, descending offsets, wrong final offset, and malformed bitmap padding.
            value_request(table_id, 2, 2, variable_nulls, b"\xff\x00", offsets=(0, 0, 0, 2)),
            value_request(table_id, 2, 3, variable_nulls, b"ab", offsets=(0, 1, 0, 2)),
            value_request(table_id, 2, 3, variable_nulls, b"ab", offsets=(0, 0, 0, 1)),
            value_request(table_id, 2, 4, b"\x82", u64_data),
            value_request(table_id, 2, 4, u64_nulls, u64_data[:-1]),
        )
        for raw in bad_values:
            with self.subTest(payload=raw[:40]):
                result = request(tool, self.store, "values", raw)
                self.assertEqual(result.returncode, 1, result.stderr[:240])
                self.assertEqual(result.stdout, b"")

    def test_failed_atomic_publish_keeps_previous_catalog_and_reopens(self):
        first, next_version = initial(), evolved()
        self.put(first)
        original = self.path.read_bytes()
        self.add(next_version, expected=1, program=gate, fault="F1")
        self.show(first)
        failed = self.add(next_version, expected=1, program=gate, fault="R1")
        self.assertEqual(failed.stdout, b"")
        self.assertEqual(self.path.read_bytes(), original)
        self.show(first)
        # Simulate the supervisor removing the stale writer lock after process death.
        self.lock.unlink(missing_ok=True)
        # Death before rename leaves the old catalog; death just after rename
        # exposes a complete new catalog. Both are independently reopened.
        killed = request(gate, self.store, "add", next_version, fault="K1")
        self.assertEqual(killed.returncode, -signal.SIGKILL)
        self.assertTrue(self.lock.exists())
        self.assertEqual(self.path.read_bytes(), original)
        self.show(first)
        self.lock.unlink(missing_ok=True)
        killed = request(gate, self.store, "add", next_version, fault="A1")
        self.assertEqual(killed.returncode, -signal.SIGKILL)
        self.assertTrue(self.lock.exists())
        self.assertEqual(self.path.read_bytes(), next_version)
        self.show(next_version)
        self.lock.unlink(missing_ok=True)
        # A failed directory sync leaves publication outcome ambiguous. Exact
        # retry must resolve it without creating a different revision.
        third = catalog(3, [(1, U64, False, "account"), (2, UTF8, True, "label"),
                            (3, BYTES, True, "payload"), (4, U64, True, "score"),
                            (5, UTF8, True, "note")])
        failed_sync = request(gate, self.store, "add", third, fault="D1")
        self.assertEqual(failed_sync.returncode, 1)
        self.assertEqual(self.path.read_bytes(), third)
        # A visible name alone cannot acknowledge an uncertain rename.
        self.add(third, expected=1, program=gate, fault="D0")
        retry = self.add(third)
        self.assertEqual(retry.returncode, 0)
        self.show(third)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("catalog_tool", type=Path)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="cb-catalog-build-") as temporary:
        output = Path(temporary)
        compiler = args.compiler.resolve()
        build(compiler, args.catalog_tool.resolve(), output)
        tool, gate = output / "catalog_tool" / "program", output / "catalog_gate"
        from unit_report import native_main
        native_main(argv=[__file__])
