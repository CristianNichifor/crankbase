# SPDX-License-Identifier: Apache-2.0
"""Check immutable checkpoint indexes plus live suffix replay against a map."""

import argparse
from pathlib import Path
import shutil
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest

WIDTH = 1500
FRAME = struct.Struct("<4sHHIQ1500Q")
ZERO_FRAME = bytes(FRAME.size)


def index_query(keys):
    return b"Q" + b"".join(struct.pack("<Q", key) for key in keys)


@unittest.skipUnless(__name__ == "__main__", "needs native live writer and indexed-current reader")
class IndexedCurrent(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cb-indexed-current-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "store").mkdir()

    def run_cli(self, root, data, expected=None):
        result = subprocess.run([indexed], cwd=root, input=data, capture_output=True, timeout=30)
        if expected is None:
            self.assertNotEqual(result.returncode, 0, result.stderr[:240])
        else:
            self.assertEqual(result.returncode, 0, result.stderr[:240])
        self.assertEqual(result.stdout, expected or b"")
        return result

    def build(self, root=None, high=None):
        expected = None if high is None else struct.pack("<Q", high)
        return self.run_cli(root or self.root, b"B", expected)

    def check_query(self, root, keys, state, base_high, current_high):
        expected = bytearray(struct.pack("<QQ", base_high, current_high))
        for key in keys:
            row = state.get(key)
            if row is None:
                expected.extend(ZERO_FRAME)
            else:
                version, sequence = row
                values = [key, version] + [(key << 48) + (version << 16) + c
                                            for c in range(2, WIDTH)]
                expected.extend(FRAME.pack(b"CBU1", WIDTH, 0, 1, sequence, *values))
        self.run_cli(root, index_query(keys), bytes(expected))

    def test_build_replay_rebuild_cutovers_and_restart(self):
        state = {}
        with serve(compiler, online, self.root, stdout=subprocess.DEVNULL) as (peer, _):
            self.append(peer, 1, 8, state)
            self.export(1)
            self.append(peer, 9, 16, state)
            self.export(2)

        # Build from the checkpointed prefix, then replay an active suffix
        # after a fresh server has appended another generation fragment.
        self.build(high=16)
        keys = [0, 1, 2, 3, 7, 0, 64, (1 << 64) - 1]
        self.check_query(self.root, keys, state, 16, 16)
        original = (self.root / "PRIMARY.live").read_bytes()

        with serve(compiler, online, self.root, stdout=subprocess.DEVNULL) as (peer, _):
            self.append(peer, 17, 24, state)
            # One more export makes the indexed reader replay a sealed suffix.
            self.export(3)
            self.append(peer, 25, 27, state)

        self.check_query(self.root, keys, state, 16, 27)
        self.assertEqual((self.root / "PRIMARY.live").read_bytes(), original)

        # A rebuild replaces the checkpoint base exactly, now at high 24.
        # The three active writes remain a replayed suffix.
        self.build(high=24)
        rebuilt = (self.root / "PRIMARY.live").read_bytes()
        self.assertNotEqual(rebuilt, original)
        self.check_query(self.root, keys, state, 24, 27)
        self.build(high=24)
        self.assertEqual((self.root / "PRIMARY.live").read_bytes(), rebuilt)

    def append(self, peer, start, end, state):
        for key, version, sequence in list(rows(end))[start - 1:end]:
            peer.sendall(packet(key, version))
            self.assertEqual(receive(peer), (sequence, sequence))
            state[key] = (version, sequence)

    def export(self, generation):
        result = subprocess.run([exporter], cwd=self.root, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr[:240])
        self.assertEqual(result.stdout, f"{generation}\n".encode())

    def test_old_base_survives_slot_reuse_and_rejects_damaged_suffix(self):
        state = {}
        with serve(compiler, online, self.root, stdout=subprocess.DEVNULL) as (peer, _):
            self.append(peer, 1, 8, state)
            self.export(1)
        self.build(high=8)
        with serve(compiler, online, self.root, stdout=subprocess.DEVNULL) as (peer, _):
            for gen in range(2, 18):
                self.append(peer, (gen - 1) * 8 + 1, gen * 8, state)
                if gen < 17:
                    self.export(gen)
            self.append(peer, 137, 139, state)
        # The base is retired from ACTIVE. Journal 17 is sealed but has no
        # checkpoint and journal 18 is active. Both must be checked.
        self.check_query(self.root, list(range(64)), state, 8, 139)
        for gen in (17, 18):
            journal = self.root / "store" / f"j{gen:016x}"
            data = journal.read_bytes()
            journal.write_bytes(data[:-1])
            self.run_cli(self.root, index_query([3]))
            journal.write_bytes(data)
        self.check_query(self.root, [3, 0], state, 8, 139)

    def test_bad_commands_corruption_wrong_store_and_held_writer(self):
        # A build without a checkpointed prefix has no base to publish.
        self.build()
        # Bad command lengths and requests beyond the reader's 64-key bound
        # fail without changing the last good index.
        for bad in (b"", b"X", b"Q", b"Q\x01", index_query(list(range(65)))):
            self.run_cli(self.root, bad)

        state = {}
        with serve(compiler, online, self.root, stdout=subprocess.DEVNULL) as (peer, _):
            self.append(peer, 1, 8, state)
            self.export(1)
            # Both operations require the writer marker to be absent.
            self.run_cli(self.root, b"B")
            self.run_cli(self.root, index_query([0]))
        self.build(high=8)
        original = (self.root / "PRIMARY.live").read_bytes()
        self.check_query(self.root, [0, 1, 64], state, 8, 8)

        for damaged in (original[:-1], original + b"x", bytes([original[0] ^ 1]) + original[1:]):
            (self.root / "PRIMARY.live").write_bytes(damaged)
            self.run_cli(self.root, index_query([0]))
        (self.root / "PRIMARY.live").write_bytes(original)
        self.check_query(self.root, [0, 1], state, 8, 8)

        # The same valid base is rejected beside a distinct, valid checkpoint
        # store with a different committed history.
        wrong = self.root.parent / (self.root.name + "-wrong")
        self.addCleanup(shutil.rmtree, wrong, ignore_errors=True)
        (wrong / "store").mkdir(parents=True)
        with serve(compiler, online, wrong, stdout=subprocess.DEVNULL) as (peer, _):
            for sequence, key in enumerate(range(20, 28), 1):
                peer.sendall(packet(key, 1))
                self.assertEqual(receive(peer), (sequence, sequence))
            result = subprocess.run([exporter], cwd=wrong, capture_output=True, timeout=30)
            self.assertEqual((result.returncode, result.stdout), (0, b"1\n"))
        (wrong / "PRIMARY.live").write_bytes(original)
        self.run_cli(wrong, index_query([0]))


if __name__ == "__main__":
    from resident import serve
    from test_generations import rows
    from test_row_server import receive
    from test_updates import packet
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("generations", type=Path)
    args = parser.parse_args()
    compiler, out = (path.resolve() for path in (args.compiler, args.generations))
    online = out / "online/program"
    exporter = out / "export_generation/program"
    indexed = out / "indexed_current/program"
    native_main(argv=[__file__])
