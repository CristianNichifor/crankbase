# SPDX-License-Identifier: Apache-2.0
"""Check the fresh-file journal experiment and recover a confirmed group after SIGKILL."""

import argparse
from pathlib import Path
import select
import signal
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest

if __package__:
    from .test_journal import flip, group, reply
    from .test_updates import SIZE, packet
else:
    from test_journal import flip, group, reply
    from test_updates import SIZE, packet


ACK = struct.Struct("<4Q")


def records(i):
    return [packet(key, i + 1, 32 * i + key + 1) for key in range(32)]


class TrialCases:
    def invoke(self, root, data, status=1):
        result = subprocess.run([self.writer], cwd=root, input=data, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, status, result.stderr[:240])
        if status:
            self.assertEqual(result.stdout, b"")
        return result.stdout

    def verify(self, root, expected, groups, replace):
        self.assertTrue((root / "JOURNAL").read_bytes() == expected)
        marker = root / "TRIAL.HEAD"
        if replace:
            self.assertEqual(marker.read_bytes(), expected[-self.footer_size:] + bytes(64 - self.footer_size))
        else:
            self.assertFalse(marker.exists())
        self.reopen(root, groups, len(expected))

    def reopen(self, root, groups, size):
        result = subprocess.run([self.recover], cwd=root, capture_output=True, check=True, timeout=30)
        self.assertEqual(result.stdout, reply(groups, groups * 32, size))

    def check_ack(self, data, high):
        sequence, seal_ns, sync_ns, total_ns = ACK.unpack(data)
        self.assertEqual(sequence, high)
        self.assertGreater(seal_ns, 0)
        self.assertGreater(sync_ns, 0)
        self.assertGreaterEqual(total_ns, seal_ns + sync_ns)

    def test_exact_bytes_and_durable_watermarks(self):
        batches = [records(i) for i in range(16)]
        data = b"".join(b"".join(batch) for batch in batches)
        expected = b"".join(self.group(32 * i + 1, batch) for i, batch in enumerate(batches))
        for mode in (0, 1):
            with self.subTest(mode=mode), TemporaryDirectory() as work:
                root = Path(work)
                answers = self.invoke(root, bytes([mode]) + data, status=0)
                self.assertEqual(len(answers), 16 * ACK.size)
                for i in range(16):
                    self.check_ack(answers[i * ACK.size:(i + 1) * ACK.size], 32 * (i + 1))
                self.verify(root, expected, 16, mode)

    def test_kill_after_ack_with_partial_input_and_refuse_reuse(self):
        batch = records(0)
        expected = self.group(1, batch)
        for mode in (0, 1):
            with self.subTest(mode=mode), TemporaryDirectory() as work:
                root = Path(work)
                with subprocess.Popen([self.writer], cwd=root, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
                    try:
                        child.stdin.write(bytes([mode]) + b"".join(batch))
                        child.stdin.flush()
                        self.assertTrue(select.select([child.stdout], [], [], 10)[0], "no acknowledgement")
                        self.check_ack(child.stdout.read1(ACK.size), 32)
                        # Keep stdin open with an incomplete second group.
                        child.stdin.write(records(1)[0][:127])
                        child.stdin.flush()
                    finally:
                        child.kill()
                    self.assertEqual(child.wait(timeout=10), -signal.SIGKILL)
                    self.assertEqual(child.stdout.read(), b"")
                self.verify(root, expected, 1, mode)
                self.invoke(root, bytes([mode]) + b"".join(batch))
                self.verify(root, expected, 1, mode)

    def test_failed_marker_replacement_leaves_unacknowledged_group(self):
        batch = records(0)
        with TemporaryDirectory() as work:
            root = Path(work)
            marker = root / "TRIAL.HEAD"
            marker.mkdir()
            self.invoke(root, b"\x01" + b"".join(batch))
            self.assertTrue(marker.is_dir())
            expected = self.group(1, batch)
            self.assertTrue((root / "JOURNAL").read_bytes() == expected)
            # Structural completeness alone cannot prove an ACK was sent.
            self.reopen(root, 1, len(expected))

    def test_malformed_input_never_publishes_first_group(self):
        batch = b"".join(records(0))
        for mode in (0, 1):
            for cut in (None, 0, 4, 6, 8, 12, 20, 28):
                with self.subTest(mode=mode, cut=cut), TemporaryDirectory() as work:
                    root = Path(work)
                    data = batch[:-1] if cut is None else flip(batch, 31 * SIZE + cut)
                    self.invoke(root, bytes([mode]) + data)
                    self.verify(root, b"", 0, False)
        for data in (b"", b"\x02"):
            with TemporaryDirectory() as work:
                root = Path(work)
                self.invoke(root, data)
                self.assertEqual(list(root.iterdir()), [])


@unittest.skipUnless(__name__ == "__main__", "needs native journal trial and recovery")
class JournalTrial(TrialCases, unittest.TestCase):
    group = staticmethod(group)
    footer_size = 16


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("writer", type=Path)
    parser.add_argument("recover", type=Path)
    args = parser.parse_args()
    JournalTrial.writer = args.writer.resolve()
    JournalTrial.recover = args.recover.resolve()
    native_main(argv=[__file__])
