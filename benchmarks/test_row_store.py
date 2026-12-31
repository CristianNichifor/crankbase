# SPDX-License-Identifier: Apache-2.0
"""Exercise the durable row writer and reader in isolated working directories."""

import argparse
from pathlib import Path
import subprocess
import tempfile
import unittest

if __package__:
    from .reader_gate import pinned_reader
    from .test_row import MASK64, checksum, expected_output, frame, word
else:
    from reader_gate import pinned_reader
    from test_row import MASK64, checksum, expected_output, frame, word


@unittest.skipUnless(__name__ == "__main__", "needs row writer and reader programs")
class NativeRowStore(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cb-row-store-")
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def call(self, executable, data, *, success=True, expected=None):
        result = subprocess.run([str(executable)], cwd=self.root, input=data,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                check=False, timeout=10)
        if success:
            self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
            if expected is not None:
                self.assertEqual(result.stdout, expected)
        else:
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stdout, b"")
        return result.stdout

    def query(self, key, snapshot, batches, *, success=True):
        expected = expected_output(batches, key, snapshot) if success else None
        return self.call(reader, word(key) + word(snapshot), success=success, expected=expected)

    def state_bytes(self):
        return {
            name: (self.root / name).read_bytes() if (self.root / name).exists() else None
            for name in ("ROW.WAL", "ROW.MANIFEST")
        }

    def test_write_read_history_retry_and_lost_response(self):
        batches = [
            [(7, MASK64, False), (9, 0, False)],
            [(7, 0, True)],
            [(7, 0, False)],
        ]
        first = frame(2, 1, batches[0])
        second = frame(9, 2, batches[1])
        third = frame(12, 3, batches[2])
        self.call(writer, first, expected=b"1\n")
        self.assertEqual((self.root / "ROW.WAL").read_bytes(), first)
        self.assertEqual(len((self.root / "ROW.MANIFEST").read_bytes()), 48)
        self.query(7, 1, batches[:1])
        self.query(7, 0, batches[:1])

        self.call(writer, second, expected=b"2\n")
        self.query(7, 2, batches[:2])
        self.query(9, 2, batches[:2])

        # Simulate a committed write whose acknowledgement was lost, then retry
        # an older exact frame. It must return the current sequence without append.
        self.call(writer, third, expected=b"3\n")
        committed = self.state_bytes()
        self.call(writer, first, expected=b"3\n")
        self.assertEqual(self.state_bytes(), committed)
        self.call(writer, third, expected=b"3\n")
        self.assertEqual(self.state_bytes(), committed)
        self.query(7, 3, batches)
        self.query(7, 2, batches)
        self.call(reader, word(7), success=False)
        self.call(reader, word(7) + word(3) + b"x", success=False)

    def test_reject_controls_without_mutation(self):
        initial = frame(4, 1, [(1, 10, False)])
        self.call(writer, initial, expected=b"1\n")
        before = self.state_bytes()
        bad_frames = [
            frame(5, 3, [(2, 20, False)]),             # sequence gap
            frame(4, 2, [(2, 20, False)]),             # batch id not increasing
            frame(0, 2, [(2, 20, False)]),             # zero batch id
            frame(5, 2, [(2, 20, False)], checksum_delta=1),
            frame(5, 2, [(2, 20, False)])[:-1],       # torn frame
            frame(5, 2, [(2, 20, False)]) + b"x",    # trailing byte
            frame(5, 2, [(2, 20, False)]) * 2,        # exactly one frame only
            frame(5, 2, []),                           # zero changes
            frame(5, 2, [(2, 3, True)]),               # delete value must be zero
            frame(5, 2, [(2, 3, False), (2, 4, False)]),  # duplicate key
            frame(5, 1, [(2, 20, False)]),             # wrong sequence
        ]
        for index, data in enumerate(bad_frames):
            with self.subTest(case=index):
                self.call(writer, data, success=False)
                self.assertEqual(self.state_bytes(), before)

        # A nonidentical retry carrying an existing batch ID is also rejected.
        changed_retry = frame(4, 1, [(1, 11, False)])
        self.call(writer, changed_retry, success=False)
        self.assertEqual(self.state_bytes(), before)

    def test_initialization_and_missing_or_orphaned_metadata(self):
        self.call(writer, frame(1, 1, [(1, 5, False)]), expected=b"1\n")
        self.assertEqual(len((self.root / "ROW.MANIFEST").read_bytes()), 48)

        with tempfile.TemporaryDirectory(prefix="cb-row-empty-wal-") as empty:
            empty_root = Path(empty)
            (empty_root / "ROW.WAL").write_bytes(b"")
            result = subprocess.run([str(writer)], cwd=empty_root,
                                    input=frame(1, 1, [(2, 6, False)]),
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    check=False, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
            self.assertEqual(result.stdout, b"1\n")
            self.assertEqual(len((empty_root / "ROW.MANIFEST").read_bytes()), 48)

        with tempfile.TemporaryDirectory(prefix="cb-row-no-manifest-") as missing:
            missing_root = Path(missing)
            (missing_root / "ROW.WAL").write_bytes(frame(1, 1, [(2, 6, False)]))
            for executable, data in ((reader, word(2) + word(1)),
                                     (writer, frame(2, 2, [(2, 7, False)]))):
                result = subprocess.run([str(executable)], cwd=missing_root, input=data,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        check=False, timeout=10)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, b"")

        with tempfile.TemporaryDirectory(prefix="cb-row-manifest-only-") as only_manifest:
            only_root = Path(only_manifest)
            (only_root / "ROW.MANIFEST").write_bytes(b"\0" * 48)
            result = subprocess.run([str(writer)], cwd=only_root,
                                    input=frame(1, 1, [(2, 6, False)]),
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    check=False, timeout=10)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stdout, b"")

    def test_corruption_and_reader_is_read_only(self):
        original = frame(1, 1, [(7, 99, False)])
        self.call(writer, original, expected=b"1\n")
        before = self.state_bytes()
        self.query(7, 1, [[(7, 99, False)]])
        self.assertEqual(self.state_bytes(), before)

        wal = self.root / "ROW.WAL"
        damaged = bytearray(wal.read_bytes())
        damaged[48] ^= 0x80
        wal.write_bytes(damaged)
        self.query(7, 1, [[(7, 99, False)]], success=False)
        self.assertEqual(self.state_bytes()["ROW.WAL"], bytes(damaged))

        wal.write_bytes(original)
        manifest = self.root / "ROW.MANIFEST"
        damaged_manifest = bytearray(manifest.read_bytes())
        damaged_manifest[0] ^= 1
        manifest.write_bytes(damaged_manifest)
        self.query(7, 1, [[(7, 99, False)]], success=False)
        self.assertEqual(manifest.read_bytes(), bytes(damaged_manifest))

        manifest.unlink()
        self.query(7, 1, [[(7, 99, False)]], success=False)

    def test_ignored_suffix_is_truncated_before_next_append(self):
        first_rows = [(1, 10, False)]
        second_rows = [(1, 20, False)]
        first = frame(1, 1, first_rows)
        second = frame(2, 2, second_rows)
        self.call(writer, first, expected=b"1\n")
        wal = self.root / "ROW.WAL"
        wal.write_bytes(first + b"torn-uncommitted-suffix")
        self.query(1, 1, [first_rows])
        self.assertEqual(wal.read_bytes(), first + b"torn-uncommitted-suffix")
        self.call(writer, second, expected=b"2\n")
        self.assertEqual(wal.read_bytes(), first + second)
        self.query(1, 2, [first_rows, second_rows])

    def test_manifest_binds_exact_log_and_rejects_missing_files(self):
        first = frame(3, 1, [(7, 99, False)])
        self.call(writer, first, expected=b"1\n")
        wal = self.root / "ROW.WAL"
        manifest = self.root / "ROW.MANIFEST"
        body = b"".join(map(word, [0x314D4252, 1, len(first), 1, checksum(first)]))
        self.assertEqual(manifest.read_bytes(), body + word(checksum(body)))
        for replacement in (None, first[:-1], frame(3, 1, [(7, 77, False)])):
            with self.subTest(replacement=replacement):
                if replacement is None:
                    wal.unlink()
                else:
                    wal.write_bytes(replacement)
                before = self.state_bytes()
                self.call(reader, word(7) + word(1), success=False)
                self.call(writer, first, success=False)
                self.call(writer, frame(4, 2, [(8, 77, False)]), success=False)
                self.assertEqual(self.state_bytes(), before)
        wal.write_bytes(first)
        manifest.unlink()
        self.call(writer, first, success=False)
        self.assertFalse(manifest.exists())

    def test_reader_pins_manifest_before_append(self):
        first = [(7, 42, False)]
        second = [(7, 0, True)]
        self.call(writer, frame(1, 1, first), expected=b"1\n")
        paused = self.root / "paused"
        wrapper = Path(__file__).resolve().with_name("pause_reader.c")
        subprocess.run(["clang", "-std=gnu11", "-O3", reader.with_name("module.c"), wrapper,
                        "-Wl,--wrap=read", "-lm", "-o", paused], check=True, timeout=180)
        with pinned_reader(paused, self.root, word(7) + word(1), expected_output([first], 7, 1)):
            self.call(writer, frame(2, 2, second), expected=b"2\n")
            self.query(7, 2, [first, second])
        self.query(7, 1, [first, second])

    def test_writer_lock(self):
        self.call(writer, frame(1, 1, [(1, 10, False)]), expected=b"1\n")
        lock_path = self.root / "ROW.WRITER"
        lock_path.write_bytes(b"held")
        before = self.state_bytes()
        self.call(writer, frame(2, 2, [(1, 11, False)]), success=False)
        self.assertEqual(self.state_bytes(), before)
        self.assertEqual(lock_path.read_bytes(), b"held")
        self.query(1, 1, [[(1, 10, False)]])
        lock_path.unlink()
        self.call(writer, frame(2, 2, [(1, 11, False)]), expected=b"2\n")

    def test_capacity_limits_leave_committed_state_intact(self):
        for batch_id in range(1, 17):
            rows = [(i, batch_id * 100 + i, False) for i in range(16)]
            current = frame(batch_id, batch_id, rows)
            self.call(writer, current, expected=f"{batch_id}\n".encode())
        before = self.state_bytes()
        self.call(writer, frame(17, 17, [(0, 999, False)]), success=False)
        self.assertEqual(self.state_bytes(), before)
        self.query(0, 16, [[(i, batch_id * 100 + i, False) for i in range(16)]
                           for batch_id in range(1, 17)])

        with tempfile.TemporaryDirectory(prefix="cb-row-key-cap-") as cap:
            cap_root = Path(cap)
            for batch_id in range(1, 9):
                rows = [(batch_id * 16 + i, 0 if i == 0 else i, i == 0)
                        for i in range(16)]
                result = subprocess.run([str(writer)], cwd=cap_root,
                                        input=frame(batch_id, batch_id, rows),
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        check=False, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
                self.assertEqual(result.stdout, f"{batch_id}\n".encode())
            before = {name: (cap_root / name).read_bytes() for name in ("ROW.WAL", "ROW.MANIFEST")}
            result = subprocess.run([str(writer)], cwd=cap_root,
                                    input=frame(9, 9, [(144, 1, False)]),
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    check=False, timeout=10)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stdout, b"")
            self.assertEqual({name: (cap_root / name).read_bytes() for name in before}, before)


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("writer", type=Path)
    parser.add_argument("reader", type=Path)
    args = parser.parse_args()
    writer = args.writer.resolve()
    reader = args.reader.resolve()
    tests = native_main(argv=[__file__], exit=False)
    if not tests.result.wasSuccessful():
        raise SystemExit(1)
