# SPDX-License-Identifier: Apache-2.0
"""Check canonical typed column publication, immutability and recovery."""

import argparse
import os
from pathlib import Path
import signal
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest

from test_catalog import initial, value_request


def page_payload(account=(7, 0, 9), labels=(b"North", None, b"")):
    table_id, revision = 0x1020304050607080, 1
    u64 = value_request(table_id, revision, 1, b"\0", struct.pack("<3Q", *account))
    nulls = bytes([sum(1 << row for row, item in enumerate(labels) if item is None)])
    data = b"".join(item or b"" for item in labels)
    offsets = [0]
    for item in labels:
        offsets.append(offsets[-1] + (0 if item is None else len(item)))
    variable = value_request(table_id, revision, 2, nulls, data, offsets=offsets)
    return b"".join(struct.pack("<Q", len(column)) + column for column in (u64, variable))


def invoke(program, store, command, payload=b"", *, fault=""):
    return subprocess.run([str(program)], cwd=store, input=command + b"\n" + payload,
                          capture_output=True, timeout=30,
                          env={**os.environ, "CB_TYPED_PAGE_FAULT": fault})


@unittest.skipUnless(__name__ == "__main__", "needs native typed-page publisher")
class TypedPublication(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cb-typed-page-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = self.root / "store"
        self.store.mkdir()
        self.page = self.store / "PAGE"
        self.lock = self.store / "CATALOG.LOCK"
        created = invoke(catalog_tool, self.store, b"put", initial())
        self.assertEqual((created.returncode, created.stdout), (0, b""), created.stderr[:240])

    def put(self, payload, program=None, fault="", success=True):
        result = invoke(program or typed_page, self.store, b"put", payload, fault=fault)
        if success:
            self.assertEqual((result.returncode, result.stdout), (0, b""), result.stderr[:240])
        else:
            self.assertNotEqual(result.returncode, 0, result.stderr[:240])
            self.assertEqual(result.stdout, b"")
        return result

    def get(self, expected, success=True):
        result = invoke(typed_page, self.store, b"get")
        if success:
            self.assertEqual((result.returncode, result.stdout), (0, expected), result.stderr[:240])
        else:
            self.assertNotEqual(result.returncode, 0, result.stderr[:240])
            self.assertEqual(result.stdout, b"")

    def test_roundtrip_exact_retry_and_immutable_page(self):
        first = page_payload()
        self.put(first)
        self.assertTrue(self.page.read_bytes().startswith(b"CBTP0001"))
        self.get(first)
        before = self.page.read_bytes()
        stamp = self.page.stat().st_mtime_ns
        self.put(first)
        self.assertEqual((self.page.read_bytes(), self.page.stat().st_mtime_ns), (before, stamp))
        self.put(page_payload(account=(7, 1, 9)), success=False)
        self.assertEqual(self.page.read_bytes(), before)
        self.get(first)

    def test_shared_catalog_lock_blocks_only_put(self):
        first = page_payload()
        self.put(first)
        self.lock.touch()
        self.put(first, success=False)
        self.get(first)
        self.lock.unlink()
        self.put(first)

    def test_initial_publication_failure_and_process_death(self):
        first = page_payload()
        failed = self.put(first, program=typed_gate, fault="R", success=False)
        self.assertEqual(failed.returncode, 1)
        self.assertFalse(self.lock.exists())
        self.assertFalse(self.page.exists())
        self.get(None, success=False)
        for mode in ("K0", "K1"):
            killed = invoke(typed_gate, self.store, b"put", first, fault=mode)
            self.assertEqual(killed.returncode, -signal.SIGKILL)
            self.assertTrue(self.lock.exists())
            self.assertEqual(self.page.exists(), mode == "K1")
            self.get(first, success=mode == "K1")
            # The only writer has been reaped by invoke.
            self.lock.unlink()
        before = self.page.read_bytes()
        stamp = self.page.stat().st_mtime_ns
        self.put(first)
        self.assertEqual((self.page.read_bytes(), self.page.stat().st_mtime_ns), (before, stamp))
        self.get(first)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    compiler, out = (path.resolve() for path in (args.compiler, args.output))
    typed_page = out / "typed_page/program"
    typed_gate = out / "typed_page/gate"
    catalog_tool = out / "catalog_tool/program"
    from unit_report import native_main
    native_main(argv=[__file__])
