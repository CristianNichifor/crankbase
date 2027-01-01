# SPDX-License-Identifier: Apache-2.0
"""Compare guarded Row transactions and interrupted publication to a serial model."""

import argparse
import os
from pathlib import Path
import random
import signal
import subprocess
from tempfile import TemporaryDirectory
import unittest

if __package__:
    from .reader_gate import pinned_reader
    from .test_row import MASK64, checksum, frame, word
else:
    from reader_gate import pinned_reader
    from test_row import MASK64, checksum, frame, word


def request(mode, payload):
    body = word(0x31544243) + word(mode) + payload
    return body + word(checksum(body))


def write(identity, snapshot, changes, strict=False):
    return request(2 if strict else 1, frame(identity, snapshot + 1, changes))


def read(keys, snapshot=MASK64):
    return request(0, word(snapshot) + b"".join(map(word, keys)))


def visible(history, keys, snapshot):
    values = {}
    for batch in history[:snapshot]:
        for key, value, deleted in batch:
            if deleted:
                values.pop(key, None)
            else:
                values[key] = value
    lines = [snapshot]
    for key in keys:
        lines.extend([int(key in values), values.get(key, 0)])
    return b"".join(f"{n}\n".encode() for n in lines)


@unittest.skipUnless(__name__ == "__main__", "needs native transaction binary and fault wrapper")
class Transactions(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def call(self, data, answer=b"", status=0, fault=None):
        env = os.environ.copy()
        if fault is not None:
            env["CB_TEST_FAULT"] = fault
        result = subprocess.run([wrapped if fault is not None else program],
                                cwd=self.root, env=env, input=data, capture_output=True, timeout=20)
        self.assertEqual((result.returncode, result.stdout), (status, answer), result.stderr)
        return result.stderr

    def files(self):
        return {name: (self.root / name).read_bytes() for name in ("ROW.WAL", "ROW.MANIFEST")}

    def test_pinned_latest_reader_survives_two_publications(self):
        keys = [1, 5, MASK64]
        history = [[(1, 90, False), (5, 0, False)],
                   [(1, 91, False), (5, 0, True), (MASK64, 45, False)],
                   [(1, 0, True), (5, 1, False), (MASK64, 46, False)]]
        self.call(write(1, 0, history[0]), b"1\n")
        paused = self.root / "paused"
        wrapper = Path(__file__).with_name("pause_reader.c").resolve()
        subprocess.run(["clang", "-std=gnu11", "-O1", program.with_name("module.c"), wrapper,
                        "-Wl,--wrap=read", "-lm", "-o", paused], check=True, timeout=180)
        with pinned_reader(paused, self.root, read(keys), visible(history, keys, 1)):
            for i in (1, 2):
                self.call(write(i + 1, i, history[i], True), f"{i + 1}\n".encode())
                self.call(read(keys), visible(history, keys, i + 1))
        for i in range(4):
            self.call(read(keys, i), visible(history, keys, i))

    def test_conflicts_and_retries_preserve_bytes(self):
        first = [(1, 8, False), (3, 0, True)]
        second = [(1, 9, False)]
        third = [(1, 8, False)]
        self.call(write(2, 0, first), b"1\n")
        self.call(write(3, 1, second), b"2\n")
        self.call(write(4, 2, third), b"3\n")
        before = self.files()
        self.call(write(2, 0, first), b"1\n")
        for changed in (write(2, 0, first[::-1]), write(2, 1, first), write(2, 0, first, True),
                        write(1, 0, first), write(5, 0, [(3, 0, False)]),
                        write(5, 1, [(7, 77, False), *second]), write(5, 1, [(7, 77, False)], True)):
            self.call(changed, status=2)
            self.assertEqual(before, self.files())
        self.call(write(5, 1, [(7, 77, False)]), b"4\n")
        self.call(write(2, 0, first), b"1\n")

    def test_interleaved_snapshot_histories(self):
        rng = random.Random(901)
        keys = list(range(12))
        history = []
        committed = []
        wal = bytearray()
        for identity in range(1, 97):
            high = len(history)
            snapshot = rng.randint(max(0, high - 4), high)
            strict = rng.randrange(3) == 0
            chosen = rng.sample(keys, rng.randint(1, 4))
            changes = [(key, 0, True) if rng.random() < 0.25 else (key, rng.getrandbits(64), False)
                       for key in chosen]
            encoded = write(identity, snapshot, changes, strict)
            touched = {k for batch in history[snapshot:] for k, _, _ in batch}
            if (strict and high != snapshot) or touched.intersection(chosen):
                self.call(encoded, status=2)
            else:
                history.append(changes)
                answer = f"{len(history)}\n".encode()
                self.call(encoded, answer)
                committed.append((encoded, answer))
                wal.extend(frame(identity * 1024 + snapshot + 512 * strict, len(history), changes))
            at = rng.randint(0, len(history))
            self.call(read(keys, at), visible(history, keys, at))
            if identity % 7 == 0:
                self.call(*rng.choice(committed))
            self.assertEqual(self.files()["ROW.WAL"], wal)
        self.call(read(keys), visible(history, keys, len(history)))

    def test_bounds_and_malformed_requests_fail_closed(self):
        changes = [(i, i, False) for i in range(16)]
        maximum = (1 << 54) - 1
        self.call(write(maximum, 0, changes, True), b"1\n")
        self.call(read(range(16)), visible([changes], range(16), 1))
        before = self.files()
        damaged = bytearray(write(5, 0, changes))
        damaged[8] = 2
        for data in (read([]), read([0], 2), read(range(17)), write(maximum + 1, 0, changes),
                     write(0, 0, changes), write(1, 257, changes), write(1, 0, changes[:1] * 2),
                     write(1, 0, changes) + b"x", request(3, b""), damaged, b""):
            self.call(data, status=1)
            self.assertEqual(before, self.files())
        (self.root / "ROW.WAL").write_bytes(before["ROW.WAL"][:-1])
        self.call(read([1], 0), status=1)
        self.call(write(maximum, 0, changes, True), status=1)

    def test_full_version_arena_keeps_retries_and_history(self):
        batch = [(i, i, False) for i in range(16)]
        for i in range(16):
            self.call(write(i + 1, i, batch), f"{i + 1}\n".encode())
        before = self.files()
        self.call(write(17, 16, batch), status=1)
        self.call(write(1, 0, batch), b"1\n")
        self.assertEqual(before, self.files())

    def test_publication_faults(self):
        history = [[(1, 2, False), (2, 4, False)], [(1, 0, True), (2, 0, False), (3, 5, False)]]
        keys = [1, 2, 3]
        first, second = write(1, 0, history[0]), write(2, 1, history[1], True)
        self.call(first, b"1\n")
        trace = self.call(second, b"2\n", fault="")
        self.assertEqual(trace, b"DWFWFRDD")
        expected = self.files()
        rename = trace.index(b"R")
        for i, operation in enumerate(trace):
            for mode in ("BAEST" if operation == ord("W") else "BAE"):
                with self.subTest(call=i + 1, mode=mode), TemporaryDirectory() as folder:
                    self.root = Path(folder)
                    self.call(first, b"1\n")
                    status = 0 if mode == "S" else 1 if mode == "E" else -signal.SIGKILL
                    observed = self.call(second, b"2\n" if not status else b"", status, f"{mode}{i + 1}")
                    self.assertTrue(observed.startswith(trace[:i + 1]))
                    # The child exited in a disposable store owned by this test.
                    (self.root / "ROW.WRITER").unlink(missing_ok=True)
                    published = mode == "S" or i > rename or (i == rename and mode == "A")
                    self.call(read(keys), visible(history, keys, 2 if published else 1))
                    self.call(read(keys, 1), visible(history, keys, 1))
                    for _ in range(2):
                        self.call(second, b"2\n")
                        self.call(read(keys), visible(history, keys, 2))
                        self.assertEqual(self.files(), expected)


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("program", type=Path)
    parser.add_argument("wrapped", type=Path)
    args = parser.parse_args()
    program, wrapped = args.program.resolve(), args.wrapped.resolve()
    native_main(argv=[__file__])
