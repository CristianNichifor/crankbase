# SPDX-License-Identifier: Apache-2.0
"""Exercise the interactive Row session protocol with native programs."""

import argparse
from pathlib import Path
import subprocess
import tempfile
import select
import time
import unittest

if __package__:
    from .test_row import expected_output, frame, word
else:
    from test_row import expected_output, frame, word


def packet(frames):
    payload = b"".join(frames)
    if not 80 <= len(payload) <= 7040:
        raise ValueError("session payload outside protocol bounds")
    return word(len(payload)) + payload


@unittest.skipUnless(__name__ == "__main__", "needs session, writer, and reader programs")
class NativeRowSession(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cb-row-session-")
        self.root = Path(self.temp.name)
        self.processes = []

    def tearDown(self):
        for process in self.processes:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
            for stream in (process.stdin, process.stdout, process.stderr):
                stream.close()
        self.temp.cleanup()

    def state_bytes(self):
        return {name: (self.root / name).read_bytes() if (self.root / name).exists() else None
                for name in ("ROW.WAL", "ROW.MANIFEST")}

    def writer_call(self, data, success=True, expected=b""):
        result = subprocess.run([str(writer)], cwd=self.root, input=data,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                check=False, timeout=10)
        self.assertEqual(result.returncode, 0 if success else 1,
                         result.stderr.decode(errors="replace"))
        self.assertEqual(result.stdout, expected if success else b"")

    def reader_call(self, key, snapshot, batches):
        result = subprocess.run([str(reader)], cwd=self.root, input=word(key) + word(snapshot),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                check=False, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        self.assertEqual(result.stdout, expected_output(batches, key, snapshot))

    def start(self):
        process = subprocess.Popen([str(session)], cwd=self.root, stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.processes.append(process)
        return process

    def write_fragments(self, process, data):
        cuts = (1, 3, 5, 11, 23, len(data))
        offset = 0
        for end in cuts:
            end = min(end, len(data))
            if end > offset:
                process.stdin.write(data[offset:end])
                process.stdin.flush()
                offset = end
                time.sleep(0.01)
        if offset < len(data):
            process.stdin.write(data[offset:])
            process.stdin.flush()

    def ack(self, process, expected):
        readable, _, _ = select.select([process.stdout], [], [], 5)
        self.assertTrue(readable, "session did not acknowledge before stdin EOF")
        self.assertEqual(process.stdout.read1(8), word(expected))
        self.assertIsNone(process.poll(), "session exited before clean EOF")

    def finish(self, process, status=0, extra=b""):
        process.stdin.close()
        self.assertEqual(process.wait(timeout=10), status,
                         process.stderr.read().decode(errors="replace"))
        self.assertEqual(process.stdout.read(), extra)

    def test_fragmented_ack_competing_writer_visibility_retries_and_reopen(self):
        rows1 = [(7, 10, False), (9, 33, False)]
        rows2 = [(7, 0, True)]
        first = frame(2, 1, rows1)
        second = frame(7, 2, rows2)
        process = self.start()
        self.write_fragments(process, packet([first]))
        self.ack(process, 1)
        committed = self.state_bytes()
        self.reader_call(7, 1, [rows1])
        self.writer_call(second, success=False)
        self.assertEqual(self.state_bytes(), committed)

        process.stdin.write(packet([second]))
        process.stdin.flush()
        self.ack(process, 2)
        self.reader_call(7, 2, [rows1, rows2])
        self.reader_call(7, 1, [rows1, rows2])
        committed = self.state_bytes()
        process.stdin.write(packet([first, second]))
        process.stdin.flush()
        self.ack(process, 2)
        self.assertEqual(self.state_bytes(), committed)
        self.finish(process)

        reopened = self.start()
        reopened.stdin.write(packet([first, second]))
        reopened.stdin.flush()
        self.ack(reopened, 2)
        self.finish(reopened)

    def test_mixed_group_and_corrupt_final_frame_are_atomic(self):
        rows1 = [(1, 11, False)]
        rows2 = [(2, 22, False)]
        rows3 = [(3, 33, False)]
        first = frame(1, 1, rows1)
        second = frame(2, 2, rows2)
        third = frame(3, 3, rows3)
        seed = self.start()
        seed.stdin.write(packet([first]))
        seed.stdin.flush()
        self.ack(seed, 1)
        self.finish(seed)
        before = self.state_bytes()

        mixed = self.start()
        mixed.stdin.write(packet([first, second]))
        mixed.stdin.close()
        self.assertEqual(mixed.wait(timeout=10), 1)
        self.assertEqual(mixed.stdout.read(), b"")
        self.assertEqual(self.state_bytes(), before)

        corrupt = self.start()
        bad = third[:-8] + word(0)
        corrupt.stdin.write(packet([second, bad]))
        corrupt.stdin.close()
        self.assertEqual(corrupt.wait(timeout=10), 1)
        self.assertEqual(corrupt.stdout.read(), b"")
        self.assertEqual(self.state_bytes(), before)

    def test_maximum_payload_sixteen_frames_retries_capacity_and_seventeen(self):
        frames = []
        batches = []
        for sequence in range(1, 17):
            rows = [(key, sequence * 100 + key, False) for key in range(16)]
            batches.append(rows)
            frames.append(frame(sequence, sequence, rows))
        self.assertEqual(sum(map(len, frames)), 7040)
        process = self.start()
        process.stdin.write(packet(frames))
        process.stdin.flush()
        self.ack(process, 16)
        self.reader_call(5, 16, batches)
        committed = self.state_bytes()

        process.stdin.write(packet(frames))
        process.stdin.flush()
        self.ack(process, 16)
        self.assertEqual(self.state_bytes(), committed)
        overflow = frame(17, 17, [(0, 1700, False)])
        process.stdin.write(packet([overflow]))
        process.stdin.flush()
        self.assertEqual(process.wait(timeout=10), 1)
        self.assertEqual(process.stdout.read(), b"")
        self.assertEqual(self.state_bytes(), committed)

    def test_bad_requests_do_not_create_a_store(self):
        seventeen = [frame(i, i, [(i, i, False)]) for i in range(1, 18)]
        data = packet(seventeen[:1])
        for bad in (word(0), word(79), word(7041), data[:7], data[:-1], packet(seventeen)):
            with self.subTest(length=len(bad)):
                run = subprocess.run([session], cwd=self.root, input=bad, capture_output=True, timeout=5)
                self.assertEqual((run.returncode, run.stdout), (1, b""), run.stderr)
                self.assertEqual(list(self.root.iterdir()), [])

    def test_truncation_or_conflict_after_ack_preserves_prior_commit(self):
        first = frame(3, 1, [(7, 42, False)])
        next_frame = frame(7, 2, [(7, 99, False)])
        changed = frame(3, 1, [(7, 41, False)])
        for bad in (packet([next_frame])[:-1], word(80)[:4], packet([changed]),
                    packet([frame(2, 2, [(7, 12, False)])])):
            run = subprocess.run([session], cwd=self.root, input=packet([first]) + bad,
                                 capture_output=True, timeout=5)
            self.assertEqual((run.returncode, run.stdout), (1, word(1)), run.stderr)
            self.assertEqual(self.state_bytes()["ROW.WAL"], first)
            self.assertFalse((self.root / "ROW.WRITER").exists())
        self.writer_call(next_frame, expected=b"2\n")
        self.reader_call(7, 2, [[(7, 42, False)], [(7, 99, False)]])


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("session", type=Path)
    parser.add_argument("writer", type=Path)
    parser.add_argument("reader", type=Path)
    args = parser.parse_args()
    session, writer, reader = (path.resolve() for path in
                               (args.session, args.writer, args.reader))
    tests = native_main(argv=[__file__], exit=False)
    if not tests.result.wasSuccessful():
        raise SystemExit(1)
