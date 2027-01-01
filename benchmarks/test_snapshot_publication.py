# SPDX-License-Identifier: Apache-2.0
"""Check atomic publication and crash recovery for PRIMARY.live."""

import argparse
import os
from pathlib import Path
import signal
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest

from test_indexed_current import ZERO_FRAME, index_query

SPAN = 8


@unittest.skipUnless(__name__ == "__main__", "needs native indexed-current programs and rename gate")
class SnapshotPublication(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cb-snapshot-publication-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "store").mkdir()

    def build(self, fault=None, high=None):
        env = dict(os.environ)
        if fault is None:
            env.pop("CB_INDEX_SNAPSHOT_FAULT", None)
        else:
            env["CB_INDEX_SNAPSHOT_FAULT"] = fault
        binary = indexed_gate if fault else indexed
        result = subprocess.run([str(binary)], cwd=self.root, input=b"B", capture_output=True,
                                timeout=30, env=env)
        if high is None:
            self.assertNotEqual(result.returncode, 0, result.stderr[:240])
        else:
            self.assertEqual(result.returncode, 0, result.stderr[:240])
            self.assertEqual(result.stdout, struct.pack("<Q", high))
        return result

    def append(self, peer, start, end):
        for key, version, sequence in list(rows(end))[start - 1:end]:
            peer.sendall(packet(key, version))
            self.assertEqual(receive(peer), (sequence, sequence))

    def export(self, generation):
        result = subprocess.run([str(exporter)], cwd=self.root, capture_output=True, timeout=30)
        self.assertEqual((result.returncode, result.stdout), (0, f"{generation}\n".encode()),
                         result.stderr[:240])

    def check_query(self, base_high, current_high):
        newest = {}
        for key, version, sequence in rows(current_high):
            newest[key] = packet(key, version, sequence)
        keys = [0, 1, 2, 3, 0, 7, 64]
        expected = bytearray(struct.pack("<QQ", base_high, current_high))
        for key in keys:
            expected.extend(newest.get(key, ZERO_FRAME))
        result = subprocess.run([str(indexed)], cwd=self.root, input=index_query(keys),
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr[:240])
        self.assertEqual(result.stdout, bytes(expected))

    def reap_then_clear_markers(self):
        # Called after subprocess.run has waited for the killed builder.
        store = self.root / "store"
        (store / "VERSIONS.WRITER").unlink(missing_ok=True)
        for marker in store.glob("PIN.*"):
            marker.unlink(missing_ok=True)

    def test_error_keeps_old_snapshot_and_post_rename_crash_keeps_new(self):
        with serve(compiler, online, self.root, stdout=subprocess.DEVNULL) as (peer, _):
            self.append(peer, 1, 8)
            self.export(1)
        self.build(high=8)
        old = (self.root / "PRIMARY.live").read_bytes()

        with serve(compiler, online, self.root, stdout=subprocess.DEVNULL) as (peer, _):
            self.append(peer, 9, 16)
            self.export(2)
            self.append(peer, 17, 19)
        failed = self.build(fault="E")
        self.assertEqual(failed.returncode, 3)
        self.assertEqual((self.root / "PRIMARY.live").read_bytes(), old)
        self.check_query(8, 19)

        self.build(high=16)
        middle = (self.root / "PRIMARY.live").read_bytes()
        with serve(compiler, online, self.root, stdout=subprocess.DEVNULL) as (peer, _):
            self.append(peer, 20, 24)
            self.export(3)
            self.append(peer, 25, 27)

        crashed = self.build(fault="A")
        self.assertEqual(crashed.returncode, -signal.SIGKILL)
        new = (self.root / "PRIMARY.live").read_bytes()
        self.assertNotEqual(new, middle)
        self.reap_then_clear_markers()
        self.check_query(24, 27)

        self.build(high=24)
        self.assertEqual((self.root / "PRIMARY.live").read_bytes(), new)
        self.check_query(24, 27)


if __name__ == "__main__":
    from resident import serve
    from test_generations import rows
    from test_row_server import receive
    from test_updates import packet
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("generations", type=Path)
    args = parser.parse_args()
    compiler, out = (path.resolve() for path in (args.compiler, args.generations))
    online = out / "online/program"
    exporter = out / "export_generation/program"
    indexed = out / "indexed_current/program"
    indexed_gate = out / "indexed_current/gate"
    native_main(argv=[__file__])
