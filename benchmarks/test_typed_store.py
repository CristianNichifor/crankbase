# SPDX-License-Identifier: Apache-2.0
"""Check multi-page typed persistence, exact byte costs and manifest publication."""

import argparse
from pathlib import Path
import signal
import struct
from tempfile import TemporaryDirectory
import unittest

from test_catalog import BYTES, U64, UTF8, catalog, corrupt, evolved, fnv64, initial, request
from test_typed_delta import REVISION, TABLE_ID, numeric_payloads, packed_page, reseal
from test_typed_page import framed
from test_typed_publication import invoke

COLUMNS = [(1, U64, False, "account"), (2, UTF8, True, "label"),
           (3, BYTES, True, "payload"), (4, U64, True, "score")]


def words(*values):
    return struct.pack(f"<{len(values)}Q", *values)


def fixture(start, rows):
    accounts = range(start, start + rows)
    labels = [("Zürich".encode(), None, b"", b"Oslo")[i % 4] for i in accounts]
    blobs = [(None, b"\x00\xff", b"", b"abc", b"\xff")[i % 5] for i in accounts]
    scores = [0 if i % 7 == 0 else (1 << 64) - 1 for i in accounts]
    nulls = sum((score == 0) << i for i, score in enumerate(scores))
    return numeric_payloads(accounts, scores, nulls.to_bytes((rows + 7) // 8, "little"),
                            labels, blobs)


def manifest(pages):
    rows = [struct.unpack_from("<Q", page, 40)[0] for page in pages]
    body = b"CBTS0001" + words(TABLE_ID, REVISION, fnv64(evolved()), len(pages), sum(rows))
    body += b"".join(words(len(page), count) + page[-8:]
                     for page, count in zip(pages, rows, strict=True))
    return body + words(fnv64(body))


@unittest.skipUnless(__name__ == "__main__", "needs native typed_store and catalog_tool")
class TypedStore(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cb-typed-store-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.index = self.root / "PAGES"
        self.lock = self.root / "CATALOG.LOCK"
        for command, body in (("put", initial()), ("add", evolved())):
            result = request(catalog_tool, self.root, command, body)
            self.assertEqual(result.returncode, 0, result.stderr[:240])
        self.pages = [fixture(0, 256), fixture(256, 65), fixture(321, 3)]

    def check(self, command, payload=b"", expected=b"", status=0, fault=""):
        result = invoke(gate if fault else program, self.root, command, payload, fault=fault)
        self.assertEqual(result.returncode, status, result.stderr[:240])
        self.assertEqual(result.stdout, expected)

    def append(self, index, **options):
        self.check(b"append", words(index) + framed(self.pages[index]), **options)

    def test_exact_persistence_reopen_and_column_order(self):
        encoded = []
        for i, page in enumerate(self.pages):
            self.append(i)
            encoded.append(packed_page(evolved(), page, COLUMNS))
            self.assertEqual(self.index.read_bytes(), manifest(encoded))
        self.check(b"info", expected=words(3, 324))
        for i, page in enumerate(self.pages):
            self.assertEqual((self.root / f"PAGE.{i}").read_bytes(), encoded[i])
            self.check(b"get", words(i), framed(page))
        for column in range(4):
            self.check(b"col", words(column + 1), framed(page[column] for page in self.pages))

        # Charge the entire store, including the schema, manifest and every page footer.
        stored = sum(path.stat().st_size for path in self.root.iterdir())
        self.assertEqual(stored, len(evolved()) + 56 + 24 * len(encoded) + sum(map(len, encoded)))
        self.assertLess(stored, sum(len(framed(page)) for page in self.pages))

    def test_page_capacity_and_last_slot_retry(self):
        # Seed the prefix directly to avoid quadratic validation during setup.
        page = packed_page(evolved(), self.pages[2], COLUMNS)
        for i in range(1023):
            (self.root / f"PAGE.{i}").write_bytes(page)
        self.index.write_bytes(manifest([page] * 1023))
        final = framed(self.pages[1])
        self.check(b"append", words(1023) + final)
        self.check(b"info", expected=words(1024, 1023 * 3 + 65))
        self.check(b"get", words(1023), final)
        self.check(b"append", words(1023) + final)
        self.check(b"append", words(1024) + final, status=1)
        self.assertFalse((self.root / "PAGE.1024").exists())
        last = packed_page(evolved(), self.pages[1], COLUMNS)
        self.assertEqual(self.index.read_bytes(), manifest([page] * 1023 + [last]))

    def test_retry_conflict_malformed_requests_and_schema_lock(self):
        self.append(0)
        self.append(1)
        before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.root.iterdir()}
        self.append(0)
        raw = framed(self.pages[2])
        for index, value in [(0, raw), (3, raw), (2, raw[:-1]), (2, raw + b"x"),
                             (2, corrupt(raw, 16)), (2, framed(self.pages[2][::-1])),
                             (2, framed([*self.pages[2][:-1], self.pages[0][-1]]))]:
            self.check(b"append", words(index) + value, status=1)
        for command, body in [(b"get", words(2)), (b"get", b""), (b"col", words(5)),
                              (b"col", words(1, 2)), (b"info", b"x")]:
            self.check(command, body, status=1)
        schema = catalog(3, COLUMNS + [(5, UTF8, True, "note")])
        self.assertEqual(request(catalog_tool, self.root, "add", schema).returncode, 1)
        self.lock.touch()
        self.append(2, status=1)
        self.check(b"info", expected=words(2, 321))
        self.lock.unlink()
        self.assertEqual(before, {p.name: (p.read_bytes(), p.stat().st_mtime_ns)
                                  for p in self.root.iterdir()})

    def assert_unreadable(self):
        self.check(b"get", words(0), status=1)
        self.check(b"col", words(1), status=1)
        self.check(b"info", status=1)
        self.append(2, status=1)
        self.assertFalse((self.root / "PAGE.2").exists())

    def test_rejects_bad_manifest_and_corrupt_later_page_before_output(self):
        self.append(0)
        self.append(1)
        original = self.index.read_bytes()
        last = self.root / "PAGE.1"
        page = last.read_bytes()
        for bad in [original[:-1], original + b"x", corrupt(original, -1),
                    *(reseal(corrupt(original, at)) for at in (0, 24, 32, 40, 72, 80, 88))]:
            self.index.write_bytes(bad)
            self.assert_unreadable()
            self.assertEqual(self.index.read_bytes(), bad)
        self.index.write_bytes(original)
        last.unlink()
        self.assert_unreadable()
        for bad in (page[:-1], corrupt(page, 100), packed_page(evolved(), fixture(260, 65), COLUMNS)):
            last.write_bytes(bad)
            self.assert_unreadable()
            self.assertEqual(last.read_bytes(), bad)
        # Recompute both outer checksums. A malformed block must still fail validation.
        malformed = reseal(corrupt(page, 48))
        last.write_bytes(malformed)
        self.index.write_bytes(manifest([(self.root / "PAGE.0").read_bytes(), malformed]))
        self.assert_unreadable()
        last.write_bytes(page)
        self.index.write_bytes(original)
        (self.root / "CATALOG").write_bytes(catalog(2, COLUMNS, table="renamed"))
        self.assert_unreadable()

    def test_first_publication_without_manifest_is_invisible(self):
        self.append(0, status=-signal.SIGKILL, fault="K0")
        self.assertTrue((self.root / "PAGE.0").exists())
        self.assertFalse(self.index.exists())
        self.check(b"info", status=1)
        self.check(b"get", words(0), status=1)
        self.check(b"col", words(1), status=1)
        self.lock.unlink()
        self.pages[0] = fixture(1000, 256)
        self.append(0)
        self.check(b"get", words(0), framed(self.pages[0]))

    def test_zone_publication_across_manifest_rename(self):
        self.check(b"zwrite", words(0) + framed(self.pages[0]))
        before = self.index.read_bytes()
        query = words(1, 256, 320, 1)
        first = len((self.root / "PAGE.0").read_bytes())
        for fault in ("K0", "K1"):
            self.check(b"zwrite", words(1) + framed(self.pages[1]),
                       status=-signal.SIGKILL, fault=fault)
            if fault == "K0":
                self.assertEqual(self.index.read_bytes(), before)
                self.check(b"agg", query, words(0, 0, 0, 0, 0, 1, 0, first))
            else:
                second = len((self.root / "PAGE.1").read_bytes())
                self.check(b"agg", query, words(65, 65, sum(range(256, 321)), 0,
                                                1, 1, second, first))
            self.lock.unlink()  # The killed process has already been reaped.
        self.append(1)
        self.check(b"info", expected=words(2, 321))

    def test_interrupted_manifest_replacement(self):
        self.append(0)
        old = self.index.read_bytes()
        for fault in ("R", "K0", "K1"):
            self.append(1, status=1 if fault == "R" else -signal.SIGKILL, fault=fault)
            self.assertEqual(self.lock.exists(), fault != "R")
            if fault == "K1":
                self.check(b"info", expected=words(2, 321))
                self.check(b"get", words(1), framed(self.pages[1]))
            else:
                self.assertEqual(self.index.read_bytes(), old)
                self.check(b"info", expected=words(1, 256))
                self.check(b"get", words(1), status=1)
                self.check(b"col", words(1), framed([self.pages[0][0]]))
                # Change the retry to prove that an orphan cannot dictate the new value.
                self.pages[1] = fixture(500 if fault == "R" else 600, 65)
            if self.lock.exists():
                self.append(1, status=1)
                self.lock.unlink()  # invoke has reaped the killed writer.
        self.append(1)
        self.check(b"info", expected=words(2, 321))
        self.check(b"get", words(0), framed(self.pages[0]))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("output", type=Path)
    out = parser.parse_args().output.resolve()
    program = out / "typed_store/program"
    gate = out / "typed_store/gate"
    catalog_tool = out / "catalog_tool/program"
    from unit_report import native_main
    native_main(argv=[__file__])
