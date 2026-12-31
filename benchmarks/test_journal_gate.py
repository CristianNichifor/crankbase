# SPDX-License-Identifier: Apache-2.0
"""Interrupt the second journal group after a real first acknowledgement."""

import argparse
import os
from pathlib import Path
import signal
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest


@unittest.skipUnless(__name__ == "__main__", "needs native journal write and sync gates")
class JournalGate(unittest.TestCase):
    def test_partial_second_group_survives_as_unapplied_suffix(self):
        self.exercise("tear")

    def test_sync_failure_leaves_complete_but_unacknowledged_group(self):
        self.exercise("sync")

    def exercise(self, fault):
        batches = [records(i) for i in range(2)]
        payload = b"".join(b"".join(batch) for batch in batches)
        for writer, scanner, encode, footer in formats:
            first = encode(1, batches[0])
            second = encode(33, batches[1])
            for mode in (0, 1):
                with self.subTest(format=first[:4], marker=mode), TemporaryDirectory() as work:
                    root = Path(work)
                    source = root / "input"
                    source.write_bytes(bytes([mode]) + payload)
                    with source.open("rb") as stream, subprocess.Popen(
                        [writer], cwd=root, stdin=stream, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                        env={**os.environ, "CB_JOURNAL_FAULT": fault},
                    ) as child:
                        try:
                            if fault == "tear":
                                self.wait_for_stop(child)
                                child.kill()
                            output, trace = child.communicate(timeout=15)
                        finally:
                            if child.poll() is None:
                                child.kill()
                    self.assertEqual(child.returncode, -signal.SIGKILL if fault == "tear" else 1)
                    self.assertEqual(trace, b"" if fault == "tear" else b"EIO")
                    self.assertEqual(len(output), ACK.size)
                    self.assertEqual(ACK.unpack(output)[0], 32)
                    if mode:
                        self.assertEqual((root / "TRIAL.HEAD").read_bytes(), first[-footer:] + bytes(64 - footer))
                    else:
                        self.assertFalse((root / "TRIAL.HEAD").exists())

                    # The complete group is visible through the page cache
                    # after EIO. This does not establish power-loss durability.
                    torn = len(second) // 2 + 1 if fault == "tear" else 0
                    valid = first if torn else first + second
                    observed = valid + second[:torn]
                    journal = root / "JOURNAL"
                    self.assertTrue(journal.read_bytes() == observed)
                    groups = 1 if torn else 2
                    result = subprocess.check_output([scanner], cwd=root, timeout=15)
                    self.assertEqual(result, reply(groups, groups * 32, len(valid), torn))
                    self.assertTrue(journal.read_bytes() == observed)

    def wait_for_stop(self, child):
        deadline = monotonic() + 15
        flags = os.WSTOPPED | os.WEXITED | os.WNOHANG | os.WNOWAIT
        while monotonic() < deadline:
            event = os.waitid(os.P_PID, child.pid, flags)
            if event is not None:
                self.assertEqual((event.si_code, event.si_status), (os.CLD_STOPPED, signal.SIGSTOP))
                return
            sleep(0.005)
        self.fail("writer never stopped inside the second group write")


if __name__ == "__main__":
    from test_journal import group, reply
    from test_journal64 import group as group64
    from test_journal_trial import ACK, records
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("writer", "scanner", "writer64", "scanner64"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    formats = ((args.writer.resolve(), args.scanner.resolve(), group, 16),
               (args.writer64.resolve(), args.scanner64.resolve(), group64, 20))
    native_main(argv=[__file__])
