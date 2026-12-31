# SPDX-License-Identifier: Apache-2.0
"""Sweep wrapped row-session faults after its first acknowledged group."""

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

INITIAL_TRACE = b"DFDWFRDDWFWFRDD"
SECOND_GROUP_TRACE = b"WFWFRDD"
FIRST = [(1, 42, False), (257, 99, False)]
NEXT = [(1, 100, False), (3, 7, False)]
THIRD = [(4, 8, False), (5, 9, False)]


def group(*encoded_frames):
    payload = b"".join(encoded_frames)
    if not 80 <= len(payload) <= 7040:
        raise ValueError("session group must contain 80 through 7040 frame bytes")
    return struct.pack("<Q", len(payload)) + payload


def query(key, snapshot):
    return struct.pack("<QQ", key, snapshot)


@unittest.skipUnless(__name__ == "__main__", "needs wrapped session writer and row reader")
class SessionCrashRecovery(unittest.TestCase):
    def write(self, root, data, fault=""):
        return subprocess.run(
            [str(writer)], cwd=root, env={**os.environ, "CB_TEST_FAULT": fault},
            input=data, capture_output=True, timeout=30,
        )

    def replay(self, root, batches):
        sequence = len(batches)
        for _ in range(2):
            run = subprocess.run(
                [str(reader)], cwd=root, input=query(1, sequence),
                capture_output=True, timeout=30,
            )
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(run.stdout, expected_output(batches, 1, sequence))

    def initialize_first_group(self, root, first_group):
        run = self.write(root, first_group)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout, struct.pack("<Q", 1))
        return run.stderr

    def run_second_group_fault(self, first_trace, second_trace, index, mode):
        first_frame = frame(1, 1, FIRST)
        next_frame = frame(2, 2, NEXT)
        third_frame = frame(3, 3, THIRD)
        self.assertEqual(len(next_frame), len(third_frame))
        first_group = group(first_frame)
        second_group = group(next_frame, third_frame)
        both_groups = first_group + second_group
        with TemporaryDirectory(prefix="cb-session-crash-") as directory:
            root = Path(directory)
            run = self.write(root, both_groups,
                             f"{mode}{len(first_trace) + index + 1}")
            expected_prefix = first_trace + second_trace[:index + 1]
            self.assertTrue(run.stderr.startswith(expected_prefix), run.stderr)

            if mode == "S":
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(run.stdout, struct.pack("<QQ", 1, 3))
                expected_trace = first_trace + second_trace[:index] + b"W" + second_trace[index:]
                self.assertEqual(run.stderr, expected_trace)
            elif mode in ("B", "A", "T"):
                self.assertEqual(run.returncode, -signal.SIGKILL, run.stderr)
                self.assertEqual(run.stderr, expected_prefix)
                # The first group was acknowledged before the second group's
                # injected failure; the second group must not be acknowledged.
                self.assertEqual(run.stdout, struct.pack("<Q", 1))
            else:
                self.assertEqual(mode, "E")
                self.assertEqual(run.returncode, 1, run.stderr)
                self.assertEqual(run.stderr, expected_prefix)
                self.assertEqual(run.stdout, struct.pack("<Q", 1))

            rename = second_trace.index(b"R")
            second_published = mode == "S" or index > rename or (index == rename and mode == "A")
            visible = [FIRST, NEXT, THIRD] if second_published else [FIRST]
            (root / "ROW.WRITER").unlink(missing_ok=True)
            self.replay(root, visible)

            # Feed the exact second group again in a fresh session. It must
            # append if absent or return the current sequence if already durable.
            retried = self.write(root, group(next_frame, third_frame))
            self.assertEqual(retried.returncode, 0, retried.stderr)
            self.assertEqual(retried.stdout, struct.pack("<Q", 3))
            self.replay(root, [FIRST, NEXT, THIRD])
            self.assertEqual((root / "ROW.WAL").read_bytes(),
                             first_frame + next_frame + third_frame)

    def test_second_group_faults_in_one_session(self):
        first_frame = frame(1, 1, FIRST)
        next_frame = frame(2, 2, NEXT)
        third_frame = frame(3, 3, THIRD)
        self.assertEqual(len(next_frame), len(third_frame))
        first_group = group(first_frame)
        second_group = group(next_frame, third_frame)

        # Learn the group boundary from complete successful sessions, each in
        # its own store. The writer must sync the directory only once at session
        # start, so the second group's trace has no leading directory sync.
        with TemporaryDirectory(prefix="cb-session-trace-first-") as directory:
            root = Path(directory)
            first_trace = self.initialize_first_group(root, first_group)
        self.assertEqual(first_trace, INITIAL_TRACE)

        with TemporaryDirectory(prefix="cb-session-trace-both-") as directory:
            root = Path(directory)
            result = self.write(root, first_group + second_group)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, struct.pack("<QQ", 1, 3))
            trace = result.stderr
        self.assertTrue(trace.startswith(first_trace), trace)
        second_trace = trace[len(first_trace):]
        self.assertEqual(second_trace, SECOND_GROUP_TRACE)

        cases = []
        for index, operation in enumerate(second_trace):
            modes = "BAEST" if operation == ord("W") else "BAE"
            cases.extend((index, mode) for mode in modes)
        print(
            f"session groups=2 first_events={first_trace.decode()} "
            f"second_events={second_trace.decode()} second_fault_cases={len(cases)}"
        )
        for index, mode in cases:
            with self.subTest(group=2, call=index + 1,
                              event=chr(second_trace[index]), mode=mode):
                self.run_second_group_fault(first_trace, second_trace, index, mode)


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("writer", type=Path)
    parser.add_argument("reader", type=Path)
    args = parser.parse_args()
    writer, reader = args.writer.resolve(), args.reader.resolve()
    native_main(argv=[__file__])
