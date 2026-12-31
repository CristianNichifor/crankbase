# SPDX-License-Identifier: Apache-2.0
"""Sweep automatic row-writer faults after two pipelined frame requests."""

import argparse
import os
from pathlib import Path
import signal
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest

if __package__:
    from .test_row import expected_output, frame
else:
    from test_row import expected_output, frame

FIRST = [(1, 42, False), (257, 99, False)]
NEXT = [(1, 100, False), (3, 7, False)]
THIRD = [(4, 8, False), (5, 9, False)]
TRACE = b"DWFWFRDD"


def request(encoded_frame):
    return struct.pack("<Q", len(encoded_frame)) + encoded_frame


def query(key, snapshot):
    return struct.pack("<QQ", key, snapshot)


@unittest.skipUnless(__name__ == "__main__", "needs wrapped automatic writer and row reader")
class AutomaticCrashRecovery(unittest.TestCase):
    def run_writer(self, root, data, fault=""):
        command = [str(automatic)]
        process = subprocess.Popen(
            command, cwd=root, env={**os.environ, "CB_TEST_FAULT": fault},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        try:
            # Both pipelined request envelopes are delivered in one write.
            written = os.write(process.stdin.fileno(), data)
            if written != len(data):
                process.kill()
                raise AssertionError(f"short test pipe write: {written}/{len(data)}")
            process.stdin.close()
            process.stdin = None
            stdout, stderr = process.communicate(timeout=30)
        except BaseException:
            if process.poll() is None:
                process.kill()
            process.wait()
            raise
        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)

    def replay(self, root, batches):
        sequence = len(batches)
        for _ in range(2):
            run = subprocess.run(
                [str(row_reader)], cwd=root, input=query(1, sequence),
                capture_output=True, timeout=30,
            )
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(run.stdout, expected_output(batches, 1, sequence))

    def initialize(self, root, first_frame):
        run = self.run_writer(root, request(first_frame))
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout, struct.pack("<Q", 1))
        self.assertEqual(run.stderr, b"DFDWFRDDWFWFRDD")

    def run_case(self, index, mode):
        first_frame = frame(1, 1, FIRST)
        next_frame = frame(2, 2, NEXT)
        third_frame = frame(3, 3, THIRD)
        self.assertEqual(len(next_frame), len(third_frame))
        pair = request(next_frame) + request(third_frame)
        with TemporaryDirectory(prefix="cb-automatic-crash-") as directory:
            root = Path(directory)
            self.initialize(root, first_frame)
            run = self.run_writer(root, pair, f"{mode}{index + 1}")
            self.assertTrue(run.stderr.startswith(TRACE[:index + 1]), run.stderr)

            if mode == "S":
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(run.stdout, struct.pack("<QQ", 3, 3))
                self.assertEqual(run.stderr, TRACE[:index] + b"W" + TRACE[index:])
            elif mode in ("B", "A", "T"):
                self.assertEqual(run.returncode, -signal.SIGKILL, run.stderr)
                self.assertEqual(run.stderr, TRACE[:index + 1])
                # No reply is sent for either pipelined request before the
                # combined group has committed.
                self.assertEqual(run.stdout, b"")
            else:
                self.assertEqual(mode, "E")
                self.assertEqual(run.returncode, 1, run.stderr)
                self.assertEqual(run.stderr, TRACE[:index + 1])
                self.assertEqual(run.stdout, b"")

            rename = TRACE.index(b"R")
            published = mode == "S" or index > rename or (index == rename and mode == "A")
            visible = [FIRST, NEXT, THIRD] if published else [FIRST]
            (root / "ROW.WRITER").unlink(missing_ok=True)
            self.replay(root, visible)

            # Retry both exact envelopes. If they were already durable, the
            # writer returns the same high sequence for each request.
            retried = self.run_writer(root, pair)
            self.assertEqual(retried.returncode, 0, retried.stderr)
            self.assertEqual(retried.stdout, struct.pack("<QQ", 3, 3))
            self.replay(root, [FIRST, NEXT, THIRD])
            self.assertEqual((root / "ROW.WAL").read_bytes(),
                             first_frame + next_frame + third_frame)

    def test_pipelined_group_publication(self):
        first_frame = frame(1, 1, FIRST)
        next_frame = frame(2, 2, NEXT)
        third_frame = frame(3, 3, THIRD)
        self.assertEqual(len(next_frame), len(third_frame))
        pair = request(next_frame) + request(third_frame)

        with TemporaryDirectory(prefix="cb-automatic-trace-") as directory:
            root = Path(directory)
            self.initialize(root, first_frame)
            success = self.run_writer(root, pair)
            self.assertEqual(success.returncode, 0, success.stderr)
            self.assertEqual(success.stdout, struct.pack("<QQ", 3, 3))
            self.assertEqual(success.stderr, TRACE)
            self.replay(root, [FIRST, NEXT, THIRD])

        cases = []
        for index, operation in enumerate(TRACE):
            modes = "BAEST" if operation == ord("W") else "BAE"
            cases.extend((index, mode) for mode in modes)
        print(f"automatic events={TRACE.decode()} cases={len(cases)}")
        for index, mode in cases:
            with self.subTest(call=index + 1, event=chr(TRACE[index]), mode=mode):
                self.run_case(index, mode)


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("automatic", type=Path)
    parser.add_argument("reader", type=Path)
    args = parser.parse_args()
    automatic, row_reader = (path.resolve() for path in (args.automatic, args.reader))
    native_main(argv=[__file__])
