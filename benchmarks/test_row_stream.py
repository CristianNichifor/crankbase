# SPDX-License-Identifier: Apache-2.0
"""Independent RCD2 snapshot, continuation and enrollment fault checks."""

import argparse
import os
from pathlib import Path
import random
import signal
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

ID = bytes(range(16))
OTHER = ID[::-1]


def request(mode, stream=ID, cursor=(0, 0, 0, 0), limit=0):
    body = struct.pack("<QQ16s5Q", 0x32444352, mode, stream, *cursor, limit)
    return body + word(checksum(body))


def reply(sent, frames, end, data):
    header = sent[:72] + struct.pack("<5Q", len(frames), checksum(b"".join(frames)), end,
                                    checksum(b"".join(frames[:end])), len(data))
    return header + word(checksum(header + data)) + data


def image(rows):
    return b"".join(struct.pack("<QQ", k, v) for k, v in sorted(rows.items()))


def anchor(frames):
    body = struct.pack("<Q16sQQ", 0x32495352, ID, len(frames), checksum(b"".join(frames)))
    return body + word(checksum(body))


@unittest.skipUnless(__name__ == "__main__", "needs native Row stream binaries")
class Stream(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.marker = self.root / "ROW.STREAM"

    def seed(self, frames):
        data = b"".join(frames)
        head = struct.pack("<5Q", 0x314D4252, 1, len(data), len(frames), checksum(data))
        (self.root / "ROW.WAL").write_bytes(data)
        (self.root / "ROW.MANIFEST").write_bytes(head + word(checksum(head)))

    def call(self, sent, expected=b"", status=0, fault=None, binary=None):
        env = os.environ.copy()
        if fault is not None:
            env["CB_TEST_FAULT"] = fault
            binary = wrapped
        result = subprocess.run([binary or stream], input=sent, env=env, cwd=self.root,
                                capture_output=True, timeout=15)
        self.assertEqual((result.returncode, result.stdout), (status, expected), result.stderr)
        return result.stderr if fault is not None else result.stdout

    def test_pinned_bootstrap_then_resume_complete_transactions(self):
        first = [(7, 42, False), (1, 0, False), (99, 0, True)]
        second = [(1, 0, True), (7, 9, False), (MASK64, MASK64, False)]
        frames = [frame(1024, 1, first), frame(2049, 2, second)]
        self.call(write(1, 0, first), b"1\n", binary=transaction)
        original = image({1: 0, 7: 42})
        self.call(request(0), reply(request(0), frames[:1], 1, original))
        self.assertEqual(self.marker.read_bytes(), anchor(frames[:1]))
        paused = self.root / "paused"
        wrapper = Path(__file__).with_name("pause_reader.c").resolve()
        subprocess.run(["clang", "-std=gnu11", "-O1", stream.with_name("module.c"), wrapper,
                        "-Wl,--wrap=read", "-lm", "-o", paused], check=True, timeout=180)
        expected = reply(request(1), frames[:1], 1, original)
        with pinned_reader(paused, self.root, request(1), expected):
            self.call(write(2, 1, second), b"2\n", binary=transaction)
            self.call(write(2, 1, second), b"2\n", binary=transaction)
        cursor, rows = client.accept(ID, expected)
        self.assertEqual(dict(rows), {1: 0, 7: 42})
        sent = client.request(ID, cursor)
        response = self.call(sent, reply(sent, frames, 2, frames[1]))
        next_cursor, batches = client.accept(ID, response, cursor)
        self.assertEqual(batches, (tuple(second),))
        with self.assertRaises(ValueError):
            client.accept(ID, response, next_cursor)
        sent = client.request(ID, next_cursor)
        self.call(sent, reply(sent, frames, 2, b""))
        for mode in (0, 1):
            self.call(request(mode), reply(request(mode), frames, 2, image({7: 9, MASK64: MASK64})))
        self.assertEqual(self.marker.read_bytes(), anchor(frames[:1]))

    def test_full_wal_bootstrap_and_random_pages(self):
        rng = random.Random(2049)
        frames = [frame(i * 5, i, [(i % 128, i * 7, False)]) for i in range(1, 257)]
        self.seed([])
        cursor, rows = client.accept(ID, self.call(request(0), reply(request(0), [], 0, b"")), enroll=True)
        self.assertEqual(rows, ())
        self.seed(frames)
        applied = {}
        while cursor.sequence < 256:
            limit = rng.randint(1, 32)
            sent = client.request(ID, cursor, limit=limit)
            end = min(cursor.sequence + limit, 256)
            expected = reply(sent, frames, end, b"".join(frames[cursor.sequence:end]))
            response = self.call(sent, expected)
            cursor, batches = client.accept(ID, response, cursor, limit=limit)
            for batch in batches:
                for key, value, deleted in batch:
                    self.assertFalse(deleted)
                    applied[key] = value
        model = {i % 128: i * 7 for i in range(1, 257)}
        self.assertEqual(applied, model)
        snap = self.call(request(1), reply(request(1), frames, 256, image(model)))
        self.assertEqual(client.accept(ID, snap), (cursor, tuple(sorted(model.items()))))

    def test_wrong_stream_changed_anchor_reordered_and_retreating_head(self):
        frames = [frame(i, i, [(i, i, False)]) for i in range(1, 5)]
        self.seed(frames[:1])
        self.call(request(1), status=1)
        self.call(request(0), reply(request(0), frames[:1], 1, image({1: 1})))
        first = checksum(frames[0])
        last = checksum(b"".join(frames))
        cursor = (1, first, 4, last)
        self.seed(frames)
        for sent in (request(0, OTHER), request(1, OTHER), request(2, OTHER, cursor, 1),
                     request(2, ID, (4, last, 1, first), 1),
                     request(2, ID, (0, checksum(b""), 4, last), 1),
                     request(2, ID, (1, first ^ 1, 4, last), 1),
                     request(2, ID, (1, first, 4, last ^ 1), 1),
                     request(2, ID, (1, first, MASK64, last), 1)):
            self.call(sent, status=2)
        self.assertEqual(self.marker.read_bytes(), anchor(frames[:1]))
        for bad in (frames[:3], frames[:3] + [frame(4, 4, [(42, 42, False)])]):
            self.seed(bad)
            self.call(request(2, ID, cursor, 1), status=2)
        self.seed([frame(1, 1, [(1, 99, False)])])
        self.call(request(0), status=2)
        self.call(request(1), status=2)
        self.assertEqual(self.marker.read_bytes(), anchor(frames[:1]))

    def test_corrupt_store_request_or_identity_never_rebinds(self):
        self.seed([])
        for sent in (request(3), request(0, bytes(16)), request(0, limit=1), request(2),
                     request(2, limit=33), request(0)[:-1], request(0) + b"x",
                     request(0)[:64] + word(1) + request(0)[72:]):
            self.call(sent, status=1)
        (self.root / "ROW.WRITER").touch()
        self.call(request(0), status=1)
        (self.root / "ROW.WRITER").unlink()
        self.assertFalse(self.marker.exists())
        self.seed([frame(1, 1, [(1, 1, False)], checksum_delta=1)])
        self.call(request(0), status=1)
        self.assertFalse(self.marker.exists())
        self.seed([])
        for bad in (anchor([])[:-1], anchor([]) + b"x", anchor([])[:32] + bytes(16)):
            self.marker.write_bytes(bad)
            for mode in (0, 1):
                self.call(request(mode), status=1)
                self.assertEqual(self.marker.read_bytes(), bad)

    def test_consumer_rejects_reordered_and_malformed_replies(self):
        frames = [frame(i, i, [(i, i, False)]) for i in range(1, 3)]
        cursor = client.Cursor(ID, 0, checksum(b""), 0, checksum(b""))
        sent = client.request(ID, cursor)
        valid = reply(sent, frames, 2, b"".join(frames))
        for bad in (valid[:-1], valid + b"x", valid[:115] + b"!" + valid[116:],
                    reply(sent, frames, 2, b"".join(reversed(frames))),
                    reply(sent, frames, 2, frames[0]), reply(sent, frames, 1, frames[0]),
                    reply(sent, frames, 2, b"".join(frames) + b"x")):
            with self.assertRaises(ValueError):
                client.accept(ID, bad, cursor)
        with self.assertRaises(ValueError):
            client.accept(ID, reply(request(1), frames, 2, image({2: 2}) + image({1: 1})))
        with self.assertRaises(ValueError):
            client.request(OTHER, cursor)

    def test_enrollment_failures_preserve_committed_history(self):
        original = frame(1, 1, [(1, 9, False)])
        self.seed([original])
        expected = reply(request(0), [original], 1, image({1: 9}))
        trace = self.call(request(0), expected, fault="")
        self.assertEqual(trace, b"DWFRDD")
        rename = trace.index(b"R")
        for i, operation in enumerate(trace):
            for mode in ("BAEST" if operation == ord("W") else "BAE"):
                with self.subTest(call=i + 1, mode=mode), TemporaryDirectory() as folder:
                    self.root = Path(folder)
                    self.seed([original])
                    status = 0 if mode == "S" else 1 if mode == "E" else -signal.SIGKILL
                    observed = self.call(request(0), expected if not status else b"", status, f"{mode}{i + 1}")
                    self.assertTrue(observed.startswith(trace[:i + 1]))
                    (self.root / "ROW.WRITER").unlink(missing_ok=True)
                    marker = self.root / "ROW.STREAM"
                    if mode == "S" or i > rename or (i == rename and mode == "A"):
                        self.assertEqual(marker.read_bytes(), anchor([original]))
                    else:
                        self.assertFalse(marker.exists())
                    self.call(request(0), expected)
                    self.assertEqual(marker.read_bytes(), anchor([original]))
                    self.assertEqual((self.root / "ROW.WAL").read_bytes(), original)


if __name__ == "__main__":
    from reader_gate import pinned_reader
    from test_row import MASK64, checksum, frame, word
    from test_transactions import write
    from unit_report import native_main

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "clients"))
    import row_stream as client

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    out = parser.parse_args().out.resolve()
    stream = out / "stream/program"
    wrapped = out / "stream-faults"
    transaction = out / "transaction/program"
    native_main(argv=[__file__])
