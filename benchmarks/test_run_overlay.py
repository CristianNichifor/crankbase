# SPDX-License-Identifier: Apache-2.0
"""Exercise bounded replay and independent pins across atomic winner publication."""

import argparse
from copy import deepcopy
from pathlib import Path
import select
import subprocess
from tempfile import TemporaryDirectory
import unittest


@unittest.skipUnless(__name__ == "__main__", "needs native winner and overlay tools")
class RunOverlay(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cb-overlay-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def publish(self, model):
        built = subprocess.run([builder], input=b"B" + model.events, cwd=self.root,
                               capture_output=True, timeout=60)
        self.assertEqual(built.returncode, 0, built.stderr[:240])
        self.assertEqual(built.stdout, model.status())
        return (self.root / "WINNERS").stat().st_ino

    def request(self, pin, command):
        pin.stdin.write(command)
        pin.stdin.flush()
        self.assertTrue(select.select([pin.stdout], [], [], 30)[0], "no response")
        response = pin.stdout.read(ROW.size)
        self.assertEqual(len(response), ROW.size, command)
        return ROW.unpack(response)

    def status(self, pin, model, base, command=b"S"):
        high = len(model.events) // ROW.size
        count = sum(row[4] != DELETED for row in model.latest.values())
        self.assertEqual(self.request(pin, command), (base, high, count, high - base, 256))

    def open(self, model):
        pin = subprocess.Popen([overlay], cwd=self.root, stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(self.close, pin)
        self.status(pin, model, len(model.events) // ROW.size)
        return pin

    def close(self, pin):
        if pin.stdin.closed:
            return
        try:
            stdout, stderr = pin.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            pin.kill()
            pin.communicate()
            raise
        self.assertEqual(pin.returncode, 0, stderr[:240])
        self.assertEqual(stdout, b"")

    def query(self, pin, model, keys):
        for key in keys:
            self.assertEqual(self.request(pin, b"Q" + WORD.pack(key)),
                             model.latest.get(key, (key, 0, 0, 0, 0)))

    def check_descriptor(self, pin, inode):
        # Linux exposes descriptors for unlinked files. A rebase must release
        # this reader's previous descriptor even when a peer still holds it.
        folder = Path(f"/proc/{pin.pid}/fd")
        if folder.is_dir():
            handles = [fd.stat().st_ino for fd in folder.iterdir()
                       if fd.readlink().name.startswith("WINNERS")]
            self.assertEqual(handles, [inode])

    def test_partial_eviction_and_pinned_generations(self):
        original = Replay()
        for key in range(LIMIT + 1):
            original.add(key, key + 1)
        first = self.publish(original)
        stale = self.open(original)
        reader = self.open(original)
        model = deepcopy(original)
        base = LIMIT + 1
        for key, value, state in [(0, 0, DELETED), (1, 0, NULL), (MAX, 0, VALUE)]:
            model.add(key, value, state)
            self.status(reader, model, base, b"A" + model.events[-ROW.size:])
        partial = deepcopy(model)
        keys = [0, 1, 2, LIMIT, MAX, MAX - 1]
        self.query(reader, partial, keys)
        for key, value, state in [(0, 42, VALUE), (MAX, 0, DELETED)]:
            model.add(key, value, state)
            self.status(reader, model, base, b"A" + model.events[-ROW.size:])
        second = self.publish(partial)
        self.assertNotEqual(first, second)
        middle = self.open(partial)
        self.query(reader, model, keys)
        self.status(reader, model, base + 3, b"R")
        self.check_descriptor(reader, second)
        self.check_descriptor(stale, first)
        self.query(reader, model, keys)
        third = self.publish(model)
        self.status(reader, model, base + 5, b"R")
        self.check_descriptor(reader, third)
        self.check_descriptor(middle, second)
        self.query(stale, original, keys)
        self.query(middle, partial, keys)
        self.close(stale)
        self.query(middle, partial, reversed(keys))
        self.query(reader, model, keys)
        self.query(self.open(model), model, keys)

    def test_full_tail_requires_publication_before_reuse(self):
        model = Replay()
        self.publish(model)
        pin = self.open(model)
        for key in range(256):
            model.add(key, key)
            self.status(pin, model, 0, b"A" + model.events[-ROW.size:])
        self.query(pin, model, [0, 255, 256])
        with self.subTest("overflow"):
            self.reject(b"".join(b"A" + ROW.pack(*row) for row in model.latest.values())
                        + b"A" + ROW.pack(256, 257, 1, 0, VALUE), 256)
        self.publish(model)
        self.status(pin, model, 256, b"R")
        model.add(0, state=DELETED)
        self.status(pin, model, 256, b"A" + model.events[-ROW.size:])
        self.query(pin, model, [0, 255])

    def reject(self, command, replies=0):
        result = subprocess.run([overlay], cwd=self.root, input=command,
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 1, result.stderr[:240])
        self.assertEqual(len(result.stdout), replies * ROW.size)

    def test_reject_stale_version_gap_and_invalid_row(self):
        model = Replay()
        model.add(0)
        self.publish(model)
        for row in [(0, 2, 1, 0, VALUE), (0, 3, 2, 0, VALUE),
                    (0, 2, 2, 1, NULL), (1, 2, 2, 0, DELETED)]:
            with self.subTest(row=row):
                self.reject(b"A" + ROW.pack(*row))
        self.reject(b"A" + bytes(39))
        self.reject(b"Q" + bytes(7))

    def test_refuse_divergence_identical_latest_winner(self):
        model = Replay()
        model.add(7, 17)
        self.publish(model)
        pin = self.open(model)
        model.add(7, 25)
        self.status(pin, model, 1, b"A" + model.events[-ROW.size:])
        fork = Replay()
        fork.add(7, 18)
        fork.add(7, 25)
        self.assertEqual(fork.latest, model.latest)
        self.publish(fork)
        self.reject_refresh(pin)

    def test_refuse_wrong_winner_despite_matching_history_digest(self):
        model = Replay()
        self.publish(model)
        pin = self.open(model)
        for value in (5, 6):
            model.add(7, value)
            self.status(pin, model, 0, b"A" + model.events[-ROW.size:])
        # Keep the raw history digest intact. Recompute the run and directory
        # checksums over a different, structurally valid winning value.
        model.hot[7] = model.latest[7] = (7, 2, 2, 9, VALUE)
        other = self.root / "other"
        other.write_bytes(model.snapshot())
        other.replace(self.root / "WINNERS")
        self.query(self.open(model), model, [7])
        self.reject_refresh(pin)

    def test_refuse_rollback_and_unseen_future(self):
        model = Replay()
        model.add(0, 1)
        self.publish(model)
        old = self.open(model)
        model.add(0, 2)
        self.publish(model)
        new = self.open(model)
        self.reject_refresh(old)
        self.publish(Replay())
        self.reject_refresh(new)

    def reject_refresh(self, pin):
        stdout, stderr = pin.communicate(b"R", timeout=30)
        self.assertEqual(pin.returncode, 1, stderr[:240])
        self.assertEqual(stdout, b"")


if __name__ == "__main__":
    from test_winner_runs import DELETED, LIMIT, MAX, NULL, ROW, VALUE, WORD, Replay
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("overlay", type=Path)
    parser.add_argument("builder", type=Path)
    args = parser.parse_args()
    overlay = args.overlay.resolve()
    builder = args.builder.resolve()
    native_main(argv=[__file__])
