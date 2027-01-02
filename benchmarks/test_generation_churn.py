# SPDX-License-Identifier: Apache-2.0
"""Cross the legacy 128-generation limit with staggered readers and a late crash."""

import argparse
from contextlib import ExitStack, contextmanager
import os
from pathlib import Path
import select
import signal
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from test_generations import LIVE, SPAN, latest, rows


LIMIT = 130


@unittest.skipUnless(__name__ == "__main__", "needs native eight-row online generation binaries")
class GenerationChurn(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cb-churn-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = self.root / "store"
        self.store.mkdir()
        self.history = list(rows(LIMIT * SPAN + 1))

    def writer(self, program="program", *, entry="online", **options):
        return serve(compiler, build / entry / program, self.root,
                     stdout=subprocess.DEVNULL, **options)

    def journal(self, gen):
        return self.store / f"j{gen:016x}"

    def write(self, peer, gen, *, omit_last=False):
        for key, version, seq in self.history[(gen-1)*SPAN:gen*SPAN-omit_last]:
            peer.sendall(packet(key, version))
            self.assertEqual(receive(peer), (seq, seq))
        if not omit_last:
            self.check_journal(gen)

    def check_journal(self, gen):
        records = self.history[(gen-1)*SPAN:gen*SPAN]
        expected = b"".join(group(seq, [packet(key, version, seq)]) for key, version, seq in records)
        self.assertTrue(self.journal(gen).read_bytes() == expected, f"journal {gen} differs")

    def verify_live(self, peer, gen, *, full=False):
        high = gen * SPAN
        if full:
            peer.sendall(packet(*self.history[high][:2]))
            self.assertEqual(receive(peer), (0, high))
        # Two keys have not changed since the first generation.
        current = latest(high)
        for key, version, seq in current:
            peer.sendall(packet(key, version))
            self.assertEqual(receive(peer), (seq, high))
        peer.sendall(LIVE)
        self.assertEqual(receive(peer), (len(current), high))
        expected = b"".join(packet(*row) for row in current)
        received = bytearray()
        while len(received) < len(expected):
            data = peer.recv(len(expected) - len(received))
            self.assertTrue(data, "short live response")
            received.extend(data)
        self.assertTrue(received == expected, f"wrong live contents after generation {gen}")

    def export(self, expected):
        result = subprocess.check_output([build / "export_generation/program"], cwd=self.root, timeout=60)
        self.assertEqual(result, f"{expected}\n".encode())

    @contextmanager
    def pinned(self, sealed, published, *, crash=False):
        # The reader must select exactly the journals after the published
        # prefix, including when the range straddles the two mask words.
        before = set(self.store.glob("PIN.*"))
        with subprocess.Popen([build / "pinned_current/program"], cwd=self.root,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as reader:
            try:
                self.assertTrue(select.select([reader.stdout], [], [], 30)[0])
                high = sealed * SPAN
                self.assertEqual(reader.stdout.readline(), f"{high}\n".encode())
                marker, = set(self.store.glob("PIN.*")) - before
                mask = (1 << sealed) - (1 << published)
                if sealed <= 128:
                    body = struct.pack("<Q", 0x314E5043) + mask.to_bytes(16, "little")
                else:
                    body = struct.pack("<3Q", 0x324E5043, sealed, mask >> (sealed - 64))
                self.assertEqual(marker.read_bytes(), body + word(checksum(body)))
                yield marker
                if crash:
                    reader.kill()
                    self.assertEqual(reader.wait(timeout=10), -signal.SIGKILL)
                    self.assertTrue(marker.exists())
                else:
                    output, _ = reader.communicate(b"R", timeout=60)
                    self.assertEqual(reader.returncode, 0)
                    self.assertTrue(output == b"".join(packet(*row) for row in latest(high)),
                                    f"sealed view changed at generation {sealed}")
                    self.assertFalse(marker.exists())
            finally:
                if reader.poll() is None:
                    reader.kill()

    def stagger_readers(self, peer):
        for gen in range(1, 16):
            self.write(peer, gen)
        with ExitStack() as older:
            older.enter_context(self.pinned(15, 0))
            self.write(peer, 16)
            self.verify_live(peer, 16, full=True)
            self.export(1)
            self.verify_live(peer, 16)  # The first retry completes the blocked switch.
            with self.pinned(16, 1):
                self.export(2)
                self.write(peer, 17)
                self.export(3)
                self.assertTrue(all(self.journal(g).exists() for g in (1, 2, 3)))
                older.close()
                self.write(peer, 18)
                self.export(4)
                self.assertFalse(self.journal(1).exists())
                self.assertTrue(all(self.journal(g).exists() for g in (2, 3, 4)))

    def churn(self, peer):
        # Keep the exporter fourteen generations behind the writer.
        for gen in range(19, 126):
            self.write(peer, gen)
            target = gen - 14
            retained = set(range(target + 1, gen + 2))
            if gen == 65:
                with self.pinned(gen, target - 1, crash=True) as stale:
                    pass
                self.export(target)
                retained.add(target)
                # The reader is reaped. Damage its marker and check that
                # an invalid mask cannot enable reclamation.
                stale.write_bytes(bytes(32))
            elif gen == 66:
                self.export(target)
                retained.update([target - 1, target])
                stale.unlink()
            elif gen % 8 == 0:
                with self.pinned(gen, target - 1):
                    self.export(target)
                    retained.add(target)
            else:
                self.export(target)
            self.assertEqual(set(self.store.glob("j*")), {self.journal(g) for g in retained})
            self.verify_live(peer, gen)

    def interrupt_last_switch(self):
        # On an existing store the gate's second ACTIVE rename is the
        # transition from 127 to 128. Kill after syncing the empty successor.
        trace = self.root / "trace"
        children = []
        response = None
        with patch.dict(os.environ, CB_GENERATION_FAULT="CB"), trace.open("wb") as sink:
            with self.assertRaisesRegex(RuntimeError, f"server exited with {-signal.SIGKILL}$"):
                with self.writer("gate", on_start=children.append, stderr=sink) as (peer, _):
                    self.verify_live(peer, 125)
                    self.write(peer, 126)
                    self.export(112)
                    self.write(peer, 127, omit_last=True)
                    peer.sendall(packet(*self.history[127 * SPAN - 1][:2]))
                    children[0].wait(timeout=30)
                    response = drain(peer)
        self.assertEqual(response, b"")
        self.assertEqual(trace.read_bytes(), b"CB")
        self.check_journal(127)
        self.assertEqual(self.journal(128).read_bytes(), b"")
        (self.store / "VERSIONS.WRITER").unlink()  # The process was reaped above.

    def check_boundary(self, active):
        # Reconstruct the exact ACTIVE bytes from independent CBJ2 records
        # and the immutable published prefix, not from the native parser.
        retired = active - 16
        manifests = b"".join((self.store / f"m{g:016x}").read_bytes()
                             for g in range(1, retired + 1))
        sizes, seals = [0] * 16, [0] * 16
        sizes[(active - 1) % 16] = retired
        seals[(active - 1) % 16] = checksum(manifests)
        for g in range(retired + 1, active):
            batch = self.history[(g - 1) * SPAN:g * SPAN]
            groups = [group(seq, [packet(k, v, seq)]) for k, v, seq in batch]
            sizes[(g - 1) % 16] = sum(map(len, groups))
            seals[(g - 1) % 16] = checksum(b"".join(x[:24] + x[-20:] for x in groups))
        body = struct.pack("<36Q", 0x31474243, 2, SPAN, active, *sizes, *seals)
        self.assertEqual((self.store / "ACTIVE").read_bytes(), body + word(checksum(body)))
        self.assertEqual(self.journal(active).read_bytes(), b"")

    def refuse(self, entry):
        with self.assertRaisesRegex(RuntimeError, "server exited with 3$"):
            with self.writer(entry=entry, on_start=lambda child: child.wait(timeout=30)):
                pass

    def cross_boundary(self):
        with self.writer(entry="retained_online") as (peer, _):
            self.verify_live(peer, 128)
            self.check_boundary(129)
        self.refuse("online")
        # A self-consistent substitution for the newest retired manifest
        # must still fail ACTIVE's independently committed prefix hash.
        marker = self.store / f"m{113:016x}"
        original = marker.read_bytes()
        body = bytearray(original[:-8])
        body[40] ^= 1
        damaged = body + word(checksum(body))
        marker.write_bytes(damaged)
        self.refuse("retained_online")
        self.assertEqual(marker.read_bytes(), damaged)
        self.check_journal(128)
        marker.write_bytes(original)

        # A CPN1 reader predates the new journal. A CPN2 reader straddles
        # the boundary. Neither replacement may race the reader it serves.
        with self.pinned(128, 127):
            with self.writer(entry="retained_online") as (peer, _):
                self.verify_live(peer, 128)
                self.write(peer, 129)
                self.verify_live(peer, 129)
                self.check_boundary(130)
            with self.pinned(129, 127):
                self.export(128)
                self.export(129)
                self.check_journal(128)
                self.check_journal(129)
            self.export(0)
            self.check_journal(128)
            self.assertFalse(self.journal(129).exists())
        self.export(0)
        self.assertEqual(list(self.store.glob("j*")), [self.journal(130)])
        with self.writer(entry="retained_online") as (peer, _):
            self.verify_live(peer, 129)
            self.write(peer, 130)
            self.verify_live(peer, 130)
            self.check_boundary(131)

    def test_rollover_with_stale_reader_and_crash_before_terminal_switch(self):
        with self.writer() as (peer, _):
            self.stagger_readers(peer)
            self.churn(peer)
        with self.pinned(125, 111):
            self.interrupt_last_switch()
            with self.writer() as (peer, _):
                self.verify_live(peer, 127)
                self.write(peer, 128)
                self.verify_live(peer, 128, full=True)
            with self.pinned(127, 112):
                for gen in range(113, 128):
                    self.export(gen)
                self.assertTrue(all(self.journal(g).exists() for g in range(112, 129)))
            self.export(0)
            self.assertTrue(all(self.journal(g).exists() for g in range(112, 126)))
            self.assertFalse(self.journal(126).exists())
            self.assertFalse(self.journal(127).exists())
        self.export(0)
        self.assertEqual(list(self.store.glob("j*")), [self.journal(128)])
        self.assertEqual(len(list(self.store.glob("m*"))), 127)
        with self.pinned(127, 127), self.writer() as (peer, _):
            self.verify_live(peer, 128, full=True)
            self.check_journal(128)
        self.cross_boundary()
        self.assertFalse(list(self.store.glob("PIN.*")))


if __name__ == "__main__":
    from resident import serve
    from test_hybrid_server import drain
    from test_journal64 import group
    from test_row import checksum, word
    from test_row_server import receive
    from test_updates import packet
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("build", type=Path)
    args = parser.parse_args()
    compiler, build = args.compiler.resolve(), args.build.resolve()
    native_main(argv=[__file__])
