# SPDX-License-Identifier: Apache-2.0
"""Exercise automatic Row grouping with independent requests on a live pipe."""

import argparse
import os
from pathlib import Path
import select
import subprocess
import tempfile
import unittest

if __package__:
    from .test_row import expected_output, frame, make_batches, word
    from .test_row_session import packet
else:
    from test_row import expected_output, frame, make_batches, word
    from test_row_session import packet


def pipeline(frames):
    return b"".join(packet([data]) for data in frames)


@unittest.skipUnless(__name__ == "__main__", "needs automatic writer and reader programs")
class AutomaticWriter(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="cb-automatic-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def committed(self):
        return {name: (self.root / name).read_bytes() for name in ("ROW.WAL", "ROW.MANIFEST")}

    def query(self, batches, key, seq):
        run = subprocess.run([reader], cwd=self.root, input=word(key) + word(seq),
                             capture_output=True, timeout=10)
        self.assertEqual((run.returncode, run.stdout), (0, expected_output(batches, key, seq)), run.stderr)

    def call(self, data, status, reply):
        run = subprocess.run([automatic], cwd=self.root, input=data, capture_output=True, timeout=10)
        self.assertEqual((run.returncode, run.stdout), (status, reply), run.stderr)

    def start(self):
        proc = subprocess.Popen([automatic], cwd=self.root, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)

        def stop():
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=10)

        self.addCleanup(stop)
        return proc

    def send(self, proc, data):
        # Keep each pipeline within one atomic Linux pipe write.
        self.assertLessEqual(len(data), os.fpathconf(proc.stdin, "PC_PIPE_BUF"))
        self.assertEqual(proc.stdin.write(data), len(data))

    def receive(self, proc, replies):
        expected = b"".join(map(word, replies))
        actual = bytearray()
        while len(actual) < len(expected):
            self.assertTrue(select.select([proc.stdout], [], [], 10)[0],
                            "writer stalled with a complete request buffered and stdin open")
            chunk = proc.stdout.read(len(expected) - len(actual))
            self.assertTrue(chunk, "writer closed before returning all acknowledgements")
            actual.extend(chunk)
        self.assertEqual(actual, expected)
        self.assertIsNone(proc.poll())

    def finish(self, proc, status=0):
        stdout, stderr = proc.communicate(timeout=10)
        self.assertEqual((proc.returncode, stdout), (status, b""), stderr)
        self.assertFalse((self.root / "ROW.WRITER").exists())

    def test_fragmented_header_and_payload_do_not_delay_prior_ack(self):
        batches = [[(7, 45, False)], [(7, 0, True)], [(7, 81, False), (9, 41, False)]]
        a, b, c = [packet([item]) for item in make_batches(batches)]
        proc = self.start()
        self.send(proc, a + b[:3])
        self.receive(proc, [1])
        self.query(batches[:1], 7, 1)
        committed = self.committed()
        self.call(b, 1, b"")
        self.assertEqual(self.committed(), committed)
        self.send(proc, b[3:] + c[:-1])
        self.receive(proc, [2])
        self.query(batches[:2], 7, 2)
        self.send(proc, c[-1:])
        self.receive(proc, [3])
        self.query(batches, 7, 1)
        self.query(batches, 9, 3)
        self.finish(proc)

    def test_seventeen_requests_split_at_sixteen_and_retry_without_append(self):
        batches = [[(42, i, False)] for i in range(1, 18)]
        frames = make_batches(batches)
        proc = self.start()
        self.send(proc, pipeline(frames))
        self.receive(proc, [16] * 16 + [17])
        self.query(batches, 42, 16)
        self.query(batches, 42, 17)
        committed = self.committed()
        self.assertEqual(committed["ROW.WAL"], b"".join(frames))
        self.send(proc, pipeline(frames[::-1]))
        self.receive(proc, [17] * 17)
        self.assertEqual(self.committed(), committed)
        self.finish(proc)
        self.call(pipeline(frames), 0, word(17) * 17)
        self.assertEqual(self.committed(), committed)

    def test_split_at_retry_and_resume_fresh_frames(self):
        batches = [[(1, n, False)] for n in range(1, 6)]
        a, b, c, d, e = make_batches(batches)
        proc = self.start()
        self.send(proc, pipeline([a]))
        self.receive(proc, [1])
        self.send(proc, pipeline([b, c, a, d, e]))
        self.receive(proc, [3, 3, 3, 5, 5])
        self.finish(proc)
        self.assertEqual(self.committed()["ROW.WAL"], a + b + c + d + e)
        self.query(batches, 1, 4)

    def test_invalid_framing_and_packed_session_payload_rejected(self):
        a, b = make_batches([[(1, 2, False)], [(2, 4, False)]])
        self.call(b"", 0, b"")
        for bad in (word(0), word(79), word(441), word(2**64 - 1), word(80)[:7],
                    pipeline([a])[:-1], packet([a, b]), packet([a[:-8] + word(0)])):
            with self.subTest(length=len(bad)):
                self.call(bad, 1, b"")
                self.assertEqual(list(self.root.iterdir()), [])

    def test_bad_checksum_aborts_a_complete_buffered_group(self):
        first, second = make_batches([[(1, 99, False)], [(1, 100, False)]])
        bad = frame(3, 3, [(2, 45, False)], checksum_delta=1)
        proc = self.start()
        self.send(proc, pipeline([first]))
        self.receive(proc, [1])
        before = self.committed()
        self.send(proc, pipeline([second, bad]))
        self.finish(proc, 1)
        self.assertEqual(self.committed(), before)

    def test_refill_across_wire_buffer_boundary(self):
        batches = [[(7, i, False)] for i in range(1, 100)]
        frames = make_batches(batches)
        # One full 7,168-byte read holds 81 complete packets and 40
        # bytes of the next. The trailing 18 requests span the refill.
        with tempfile.TemporaryFile() as stream:
            stream.write(pipeline(frames))
            stream.seek(0)
            result = subprocess.run([automatic], cwd=self.root, stdin=stream, capture_output=True, timeout=10)
        replies = b"".join(word(n) * 16 for n in range(16, 81, 16))
        replies += word(81) + word(97) * 16 + word(99) * 2
        self.assertEqual((result.returncode, result.stdout), (0, replies), result.stderr)
        self.assertEqual(self.committed()["ROW.WAL"], b"".join(frames))
        self.query(batches, 7, 82)

    def test_truncation_or_conflict_preserves_acknowledged_prefix(self):
        first, second = make_batches([[(1, 99, False)], [(1, 100, False)]])
        proc = self.start()
        self.send(proc, pipeline([first, second])[:-1])
        self.receive(proc, [1])
        before = self.committed()
        self.finish(proc, 1)
        for bad in (frame(1, 1, [(1, 98, False)]), frame(1, 2, [(1, 42, False)]),
                    frame(3, 3, [(1, 42, False)]), frame(2, 2, [(1, 42, False)], checksum_delta=1)):
            self.call(pipeline([bad]), 1, b"")
            self.assertEqual(self.committed(), before)
        self.call(pipeline([second]), 0, word(2))

    def test_maximum_frame_size_and_version_capacity(self):
        batches = [[(k, seq, False) for k in range(16)] for seq in range(1, 17)]
        frames = make_batches(batches)
        proc = self.start()
        for start in (0, 8):
            self.send(proc, pipeline(frames[start:start + 8]))
            self.receive(proc, [start + 8] * 8)
        self.query(batches, 15, 16)
        before = self.committed()
        self.send(proc, pipeline([frame(17, 17, [(1, 77, False)])]))
        self.finish(proc, 1)
        self.assertEqual(self.committed(), before)


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("automatic", type=Path)
    parser.add_argument("reader", type=Path)
    args = parser.parse_args()
    automatic, reader = args.automatic.resolve(), args.reader.resolve()
    native_main(argv=[__file__])
