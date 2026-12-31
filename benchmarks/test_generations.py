# SPDX-License-Identifier: Apache-2.0
"""Drive real CBU1 peers through repeated eight-row cutovers and interrupted online exports."""

import argparse
from contextlib import contextmanager
import os
from pathlib import Path
import select
import shutil
import signal
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest
from unittest.mock import patch


SPAN = 8
MAX_GENERATIONS = 16


def build(compiler, out):
    # Keep the real 1,500-column records, page size and journal codec. Only
    # shorten the generation boundary to make the crash schedule affordable.
    root = Path(__file__).resolve().parents[1] / "engine"
    out.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=out) as directory:
        src = Path(directory) / "hybrid"
        shutil.copytree(root / "hybrid", src)
        shutil.copytree(root / "column", src.parent / "column")
        replace_once(src / "generations.crk", "pub const SPAN: usize = 65536",
                     f"pub const SPAN: usize = {SPAN}")
        for entry in ("online", "export_generation", "pinned_current"):
            target = out / entry
            subprocess.run([sys.executable, compiler / "crank", "build", src / f"{entry}.crk",
                            "--target", "native", "--release", "--memory-limit", "8MiB", "-o", target],
                           stdout=sys.stderr, timeout=180, check=True)
            if entry != "pinned_current":
                subprocess.run(["clang", "-std=gnu11", "-O1", target / "module.c",
                                Path(__file__).with_name("generation_gate.c"), "-Wl,--wrap=write",
                                "-Wl,--wrap=renameat", "-Wl,--wrap=unlinkat", "-lm", "-o", target / "gate"],
                               timeout=120, check=True)


def rows(high):
    # Keep two cold keys through later generations to catch loss of retry
    # state when the first journal is reclaimed.
    versions = [0] * 4
    for index in range(high):
        key = index if index < 4 else index % 2
        versions[key] += 1
        yield key, versions[key], index + 1


def latest(high):
    by_key = {key: (key, version, seq) for key, version, seq in rows(high)}
    return [by_key[key] for key in sorted(by_key)]


def wait_stopped(child):
    deadline = monotonic() + 10
    while monotonic() < deadline:
        event = os.waitid(os.P_PID, child.pid, os.WSTOPPED | os.WEXITED | os.WNOHANG | os.WNOWAIT)
        if event is not None:
            if (event.si_code, event.si_status) == (os.CLD_STOPPED, signal.SIGSTOP):
                return
            raise AssertionError(f"child exited before test gate: {event}")
        sleep(0.005)
    raise AssertionError("child did not reach test gate")


@unittest.skipUnless(__name__ == "__main__", "needs native online writer, checkpoint and pin fixtures")
class Generations(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cb-generations-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = self.root / "store"
        self.store.mkdir()

    def writer(self, program=None, **options):
        return serve(compiler, program or online, self.root, stdout=subprocess.DEVNULL, **options)

    def append(self, peer, start, end):
        for key, version, seq in list(rows(end))[start - 1:]:
            peer.sendall(packet(key, version))
            self.assertEqual(receive(peer), (seq, seq))

    def retry(self, peer, high):
        for key, version, seq in latest(high):
            peer.sendall(packet(key, version))
            self.assertEqual(receive(peer), (seq, high))

    def export(self, expected):
        result = subprocess.run([exporter], cwd=self.root, timeout=30, check=True, capture_output=True)
        self.assertEqual(result.stdout, f"{expected}\n".encode())

    def journal(self, gen):
        return self.store / f"j{gen:016x}"

    def validate_checkpoint(self, gen):
        end = gen * SPAN
        records = [packet(*row) for row in list(rows(end))[-SPAN:]]
        groups = [group(i, [record]) for i, record in enumerate(records, end - SPAN + 1)]
        with TemporaryDirectory() as directory:
            reference = Path(directory)
            descriptor = write_segment(reference, end, gen, [VALUES.unpack_from(r, HEADER.size) for r in records])
            self.assertTrue(segment_path(self.store, gen).read_bytes() == segment_path(reference, gen).read_bytes())
            self.assertEqual(sidecar_path(self.store, gen).read_bytes(), expected_sidecar(reference, descriptor, WIDTH))
        seals = b"".join(g[:24] + g[-20:] for g in groups)
        size, seal = sum(map(len, groups)), checksum(seals)
        body = struct.pack("<7Q", 0x314D4247, 1, SPAN, gen, size, seal, descriptor[-1])
        self.assertEqual((self.store / f"m{gen:016x}").read_bytes(), body + word(checksum(body)))
        return size, seal

    @contextmanager
    def held_snapshot(self, high):
        with subprocess.Popen([reader], cwd=self.root, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
            try:
                self.assertTrue(select.select([child.stdout], [], [], 10)[0], "no snapshot handshake")
                self.assertEqual(child.stdout.readline(), f"{high}\n".encode())
                yield
                result, _ = child.communicate(b"R", timeout=10)
                self.assertEqual(child.returncode, 0)
                self.assertTrue(result == b"".join(packet(*row) for row in latest(high)), "snapshot changed")
            finally:
                if child.poll() is None:
                    child.kill()

    def test_suspended_export_preserves_pins_and_foreground_progress(self):
        with self.writer() as (peer, _):
            self.append(peer, 1, SPAN + 1)
            with self.held_snapshot(SPAN):
                # Stop the exporter before writing its first PAX header.
                with subprocess.Popen([export_gate], cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                      env=dict(os.environ, CB_GENERATION_FAULT="WP")) as worker:
                    try:
                        wait_stopped(worker)
                        self.append(peer, SPAN + 2, SPAN * 2)
                        self.retry(peer, SPAN * 2)
                        self.assertIsNone(worker.poll())
                        worker.send_signal(signal.SIGCONT)
                        self.assertEqual(worker.communicate(timeout=30), (b"1\n", b"WP"))
                        self.assertEqual(worker.returncode, 0)
                    finally:
                        if worker.poll() is None:
                            worker.kill()
                self.assertTrue(self.journal(1).exists())
                with self.held_snapshot(SPAN * 2):
                    self.append(peer, SPAN * 2 + 1, SPAN * 3 + 1)
                    self.export(2)
                    self.export(3)
                    self.assertTrue(all(self.journal(gen).exists() for gen in (1, 2, 3)))
                self.export(0)
                self.assertTrue(self.journal(1).exists())
            self.export(0)
            sizes, seals = [0] * MAX_GENERATIONS, [0] * MAX_GENERATIONS
            for gen in (1, 2, 3):
                self.assertFalse(self.journal(gen).exists())
                sizes[gen - 1], seals[gen - 1] = self.validate_checkpoint(gen)
            body = struct.pack("<36Q", 0x31474243, 1, SPAN, 4, *sizes, *seals)
            self.assertEqual((self.store / "ACTIVE").read_bytes(), body + word(checksum(body)))
            self.assertFalse(list(self.store.glob("PIN.*")))
            with self.held_snapshot(SPAN * 3):
                self.retry(peer, SPAN * 3 + 1)
        with self.writer() as (peer, _):
            self.retry(peer, SPAN * 3 + 1)
            self.append(peer, SPAN * 3 + 2, SPAN * 3 + 2)

    def test_pin_slots_are_bounded_and_stale_pin_defers_reclamation(self):
        with self.writer() as (peer, _):
            self.append(peer, 1, SPAN)
        markers = [self.store / f"PIN.{i:02d}" for i in range(64)]
        for marker in markers:
            marker.touch()
        result = subprocess.run([reader], cwd=self.root, input=b"R", capture_output=True, timeout=10)
        self.assertEqual((result.returncode, result.stdout), (2, b""))
        self.assertTrue(all(marker.exists() for marker in markers))
        for marker in markers[:-1]:
            marker.unlink()
        self.export(1)
        self.assertTrue(self.journal(1).exists())
        markers[-1].unlink()
        self.export(0)
        self.assertFalse(self.journal(1).exists())
        with self.held_snapshot(SPAN):
            pass

    def test_pinned_input_corruption_cannot_switch_snapshot_backing(self):
        with self.writer() as (peer, _):
            self.append(peer, 1, SPAN)
        with subprocess.Popen([reader], cwd=self.root, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
            try:
                self.assertTrue(select.select([child.stdout], [], [], 10)[0])
                self.assertEqual(child.stdout.readline(), f"{SPAN}\n".encode())
                self.export(1)
                # The reader must still consume its original journal, even
                # though a different and valid PAX copy has appeared.
                source = self.journal(1)
                original = source.read_bytes()
                source.write_bytes(flip(original, 255))
                self.assertEqual(child.communicate(b"R", timeout=10)[0], b"")
                self.assertEqual(child.returncode, 3)
                source.write_bytes(original)
            finally:
                if child.poll() is None:
                    child.kill()
        self.assertFalse(list(self.store.glob("PIN.*")))
        self.export(0)
        with self.held_snapshot(SPAN):
            pass

    def test_failed_or_interrupted_active_rename_never_acknowledges_early(self):
        for fault in ("CB", "CA", "CE"):
            with self.subTest(fault=fault):
                for path in self.store.iterdir():
                    path.unlink()
                status = 3 if fault == "CE" else -signal.SIGKILL
                children = []
                trace = self.root / "trace"
                response = None
                with patch.dict(os.environ, CB_GENERATION_FAULT=fault), trace.open("wb") as sink:
                    with self.assertRaisesRegex(RuntimeError, f"server exited with {status}$"):
                        with self.writer(writer_gate, on_start=children.append, stderr=sink) as (peer, _):
                            self.append(peer, 1, SPAN - 1)
                            peer.sendall(packet(*list(rows(SPAN))[-1][:2]))
                            children[0].wait(timeout=10)
                            response = drain(peer)
                self.assertEqual(response, b"")
                self.assertEqual(trace.read_bytes(), fault.encode())
                if status < 0:
                    (self.store / "VERSIONS.WRITER").unlink()
                with self.writer() as (peer, _):
                    self.append(peer, SPAN, SPAN + 1)
                    self.retry(peer, SPAN + 1)

    def test_export_restart_does_not_drop_the_successor(self):
        for fault in ("WT", "WE", "MB", "MA", "ME", "UB", "UA", "UE"):
            with self.subTest(fault=fault):
                for path in self.store.iterdir():
                    path.unlink()
                with self.writer() as (peer, _):
                    self.append(peer, 1, SPAN + 1)
                    result = subprocess.run([export_gate], cwd=self.root, capture_output=True, timeout=30,
                                            env=dict(os.environ, CB_GENERATION_FAULT=fault))
                    self.assertEqual(result.stderr, fault.encode())
                    self.assertEqual(result.returncode, 3 if fault.endswith("E") else -signal.SIGKILL)
                    self.assertEqual(result.stdout, b"")
                    if result.returncode < 0:
                        (self.store / "GENERATION.EXPORT").unlink()
                    self.append(peer, SPAN + 2, SPAN + 2)
                published = (self.store / "m0000000000000001").exists()
                if not published:
                    self.assertTrue(self.journal(1).exists())
                self.export(0 if published else 1)
                self.validate_checkpoint(1)
                self.assertFalse(self.journal(1).exists())
                with self.writer() as (peer, _):
                    self.retry(peer, SPAN + 2)

    def refuse(self, program):
        before = fingerprints(self.store)
        with self.assertRaisesRegex(RuntimeError, "server exited with 3$"):
            with self.writer(program, on_start=lambda child: child.wait(timeout=10)):
                pass
        self.assertEqual(fingerprints(self.store), before)

    def test_legacy_and_online_formats_are_mutually_exclusive(self):
        with self.writer() as (peer, _):
            self.append(peer, 1, 1)
        for program in (legacy, cbj2):
            self.refuse(program)
            for path in self.store.iterdir():
                path.unlink()
            with self.writer(program) as (peer, _):
                self.append(peer, 1, 1)
            self.refuse(online)
            for path in self.store.iterdir():
                path.unlink()
            with self.writer() as (peer, _):
                self.append(peer, 1, 1)

    def test_two_ready_peers_cross_cutover_and_retry_on_restart(self):
        children = []
        with self.writer(on_start=children.append) as (first, _), connect(first) as second:
            self.append(first, 1, SPAN - 1)
            # Prime the second socket, then queue both frames before the
            # writer can read either. Kernel readiness order is unspecified.
            self.retry(second, SPAN - 1)
            child = children[0]
            child.send_signal(signal.SIGSTOP)
            try:
                wait_stopped(child)
                first.sendall(packet(4, 1))
                second.sendall(packet(5, 1))
            finally:
                child.send_signal(signal.SIGCONT)
            replies = sorted((*receive(peer), key) for peer, key in ((first, 4), (second, 5)))
            self.assertEqual([seq for seq, _, _ in replies], [SPAN, SPAN + 1])
            self.assertIn(replies[0][1], (SPAN, SPAN + 1))
            self.assertEqual(replies[1][1], SPAN + 1)
        for gen, (seq, _, key) in enumerate(replies, 1):
            self.assertTrue(self.journal(gen).read_bytes().endswith(group(seq, [packet(key, 1, seq)])))
        self.export(1)
        with self.writer() as (peer, _):
            for seq, _, key in replies:
                peer.sendall(packet(key, 1))
                self.assertEqual(receive(peer), (seq, SPAN + 1))

    def test_capacity_survives_restart_and_allows_exact_retries(self):
        high = MAX_GENERATIONS * SPAN
        with self.writer() as (peer, _):
            self.append(peer, 1, high)
            self.append_capacity(peer, high)
        with self.writer() as (peer, _):
            self.append_capacity(peer, high)
            with self.held_snapshot(high - SPAN):
                pass

    def append_capacity(self, peer, high):
        peer.sendall(packet(*list(rows(high + 1))[-1][:2]))
        self.assertEqual(receive(peer), (0, high))
        self.retry(peer, high)

    def test_reject_damaged_checkpoint_and_torn_tail(self):
        with self.writer() as (peer, _):
            self.append(peer, 1, SPAN + 1)
        self.export(1)
        # A partial active generation cannot have started a successor.
        self.journal(3).touch()
        self.refuse(online)
        self.journal(3).unlink()
        for name in ("ACTIVE", "m0000000000000001", "s0000000000000001", "c0000000000000001", "j0000000000000002"):
            with self.subTest(name=name):
                path = self.store / name
                original = path.read_bytes()
                for bad in (original[:-1], flip(original, len(original) // 2)):
                    path.write_bytes(bad)
                    self.refuse(online)
                    path.write_bytes(original)


if __name__ == "__main__":
    from resident import serve
    from test_hybrid_server import drain
    from test_journal import flip
    from test_journal64 import group
    from test_rotation import fingerprints
    from test_row import checksum, word
    from test_row_server import receive
    from test_selective import expected_sidecar, sidecar_path
    from test_store import segment_path, write_segment
    from test_updates import HEADER, VALUES, WIDTH, connect, packet
    from trials import replace_once
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("--build", required=True, type=Path)
    parser.add_argument("--legacy", required=True, type=Path)
    parser.add_argument("--cbj2", required=True, type=Path)
    args = parser.parse_args()
    compiler, out, legacy, cbj2 = (p.resolve() for p in (args.compiler, args.build, args.legacy, args.cbj2))
    build(compiler, out)
    online = out / "online/program"
    writer_gate = out / "online/gate"
    exporter = out / "export_generation/program"
    export_gate = out / "export_generation/gate"
    reader = out / "pinned_current/program"
    native_main(argv=[__file__])
