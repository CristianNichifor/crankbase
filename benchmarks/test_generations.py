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
from time import monotonic, monotonic_ns, sleep
import unittest
from unittest.mock import patch


SPAN = 8
SLOTS = 16
SYNC_UNIT = 128 * 1024
SYNC_MODES = (1, 2, 4, 8)
SCALED_MODES = (4, 8)
LIVE = struct.pack("<4sHHIQ", b"CBL1", 1500, 0, 0, 0) + bytes(12000)


def build(compiler, out):
    # Keep the real 1,500-column records, page size and journal codec. Only
    # shorten the generation boundary and, for fault builds, sync interval.
    root = Path(__file__).resolve().parents[1] / "engine"
    out.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=out) as directory:
        src = Path(directory) / "hybrid"
        shutil.copytree(root / "hybrid", src)
        shutil.copytree(root / "column", src.parent / "column")
        replace_once(src / "generations.crk", "pub const SPAN: usize = 65536",
                     f"pub const SPAN: usize = {SPAN}")

        def compile_entry(entry, suffix=""):
            target = out / (entry + suffix)
            subprocess.run([sys.executable, compiler / "crank", "build", src / f"{entry}.crk",
                            "--target", "native", "--release", "--memory-limit", "8MiB", "-o", target],
                           stdout=sys.stderr, timeout=180, check=True)
            if entry == "indexed_current":
                subprocess.run(["clang", "-std=gnu11", "-O1", target / "module.c",
                                Path(__file__).with_name("index_snapshot_gate.c"),
                                "-Wl,--wrap=renameat", "-lm", "-o", target / "gate"],
                               timeout=120, check=True)
            elif entry in ("pg_anchored", "pg_grouped"):
                subprocess.run(["clang", "-std=gnu11", "-O1", target / "module.c",
                                Path(__file__).with_name("anchored_gate.c"), "-Wl,--wrap=write",
                                "-Wl,--wrap=renameat", "-Wl,--wrap=fsync", "-Wl,--wrap=send",
                                "-lm", "-o", target / "gate"],
                               timeout=120, check=True)
            elif entry not in ("paced_generation", "indexed_query_server", "init_anchored", "retained_online"):
                extra = ([Path(__file__).with_name("writeback_gate.c"), "-Wl,--wrap=sync_file_range"]
                         if entry == "writeback_generation" else [])
                subprocess.run(["clang", "-std=gnu11", "-O1", target / "module.c", *extra,
                                Path(__file__).with_name("generation_gate.c"), "-Wl,--wrap=write",
                                "-Wl,--wrap=renameat", "-Wl,--wrap=unlinkat", "-Wl,--wrap=fsync",
                                "-Wl,--wrap=send",
                                "-lm", "-o", target / "gate"],
                               timeout=120, check=True)

        modes = [f"sync{n}_generation" for n in SYNC_MODES]
        for entry in ("online", "retained_online", "export_generation", "pinned_current", "paced_generation", "scoped_updates", "sql_history", "pg_current", "pg_indexed", "pg_wide",
                      "init_anchored", "pg_anchored", "pg_grouped", "writeback_generation", "query_server", "indexed_current", "indexed_query_server", *modes):
            compile_entry(entry)
        # The 1 and 2 MiB modes already reach intermediate barriers on
        # one padded page. Scale only the two longer intervals for faults.
        replace_once(src / "journal_pax.crk", "const MIB: usize = 1048576",
                     f"const MIB: usize = {SYNC_UNIT}")
        for mode in SCALED_MODES:
            compile_entry(f"sync{mode}_generation", "_short")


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

    def export(self, expected, program=None):
        result = subprocess.run([program or exporter], cwd=self.root, timeout=30, check=True, capture_output=True)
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

    def pins(self):
        masks = []
        for path in self.store.glob("PIN.*"):
            record = path.read_bytes()
            magic, low, high, digest = struct.unpack("<4Q", record)
            self.assertEqual((magic, digest), (0x314E5043, checksum(record[:24])))
            masks.append(low | (high << 64))
        return sorted(masks)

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
                    self.assertTrue(all(self.journal(gen).exists() for gen in (1, 2)))
                    self.assertFalse(self.journal(3).exists())
                    self.assertEqual(self.pins(), [1, 2])
                self.export(0)
                self.assertTrue(self.journal(1).exists())
                self.assertFalse(self.journal(2).exists())
                self.assertEqual(self.pins(), [1])
            self.export(0)
            sizes, seals = [0] * SLOTS, [0] * SLOTS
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

    def sync_offsets(self, mode, short):
        payload = 256 * WIDTH * 8
        step = mode * (SYNC_UNIT if short else 1024**2)
        return [*range(step, payload, step), payload]

    def sync_trace(self, mode, *, short=False, fault=""):
        name = f"sync{mode}_generation" + ("_short" if short else "")
        result = subprocess.run([out / name / "gate"], cwd=self.root, timeout=30, capture_output=True,
                                env=dict(os.environ, CB_SEGMENT_TRACE="1", CB_GENERATION_FAULT=fault))
        offsets = self.sync_offsets(mode, short)
        trace = [struct.pack("=q", 80 + offset) for offset in offsets]
        if fault:
            index = int(fault[0])
            expected = b"".join(trace[:index]) + fault.encode()
            if fault.endswith("E") and index < len(trace):
                # build_segment syncs and closes even on conversion errors.
                expected += trace[index - 1]
            self.assertEqual(result.stderr, expected)
            self.assertEqual(result.returncode, 3 if fault.endswith("E") else -signal.SIGKILL)
            self.assertEqual(result.stdout, b"")
            if result.returncode < 0:
                (self.store / "GENERATION.EXPORT").unlink()
        else:
            self.assertEqual(result.stderr, b"".join(trace))
            self.assertEqual((result.returncode, result.stdout), (0, b"1\n"))

    def test_segment_sync_offsets_and_checkpoint_bytes(self):
        with self.writer() as (peer, _):
            self.append(peer, 1, SPAN + 1)
        with TemporaryDirectory() as directory:
            seed = Path(directory) / "seed"
            shutil.copytree(self.store, seed)
            self.export(1)
            self.validate_checkpoint(1)
            reference = fingerprints(self.store)
            for mode in SYNC_MODES:
                for short in ((False, True) if mode in SCALED_MODES else (False,)):
                    with self.subTest(mode=mode, short=short):
                        shutil.rmtree(self.store)
                        shutil.copytree(seed, self.store)
                        self.sync_trace(mode, short=short)
                        self.assertEqual(fingerprints(self.store), reference)

    def test_writeback_hints_keep_final_barrier_and_authoritative_journal(self):
        with self.writer() as (peer, _):
            self.append(peer, 1, SPAN + 1)
        step = 1 << 20
        first = struct.pack("=qq", 80, step)
        second = struct.pack("=qq", 80 + step, step)
        barrier = struct.pack("=q", 80 + 256 * WIDTH * 8)
        # One eight-row generation still occupies a full 3,072,000-byte
        # payload. The last partial interval only needs the final barrier.
        tool = out / "writeback_generation"
        with TemporaryDirectory() as directory:
            seed = Path(directory) / "seed"
            shutil.copytree(self.store, seed)
            before = fingerprints(seed)
            self.export(1, tool / "program")
            self.validate_checkpoint(1)
            reference = fingerprints(self.store)
            for fault, expected in (
                ("accepted", first + second + barrier),
                ("unsupported", first + barrier),
                ("interrupt", first + first + second + barrier),
                ("error", first + second + struct.pack("=q", 80 + 2 * step)),
                ("final", first + second + barrier + b"1E"),
            ):
                with self.subTest(fault=fault):
                    shutil.rmtree(self.store)
                    shutil.copytree(seed, self.store)
                    env = dict(os.environ, CB_HINT_FAULT=fault, CB_SEGMENT_TRACE="1",
                               CB_GENERATION_FAULT="1E" if fault == "final" else "")
                    result = subprocess.run([tool / "gate"], cwd=self.root, timeout=30,
                                            capture_output=True, env=env)
                    self.assertEqual(result.stderr, expected)
                    if fault in ("error", "final"):
                        self.assertEqual((result.returncode, result.stdout), (3, b""))
                        after = fingerprints(self.store)
                        del after["s0000000000000001"]
                        self.assertEqual(after, before)
                        with self.writer() as (peer, _):
                            self.retry(peer, SPAN + 1)
                        self.export(1, tool / "program")
                    else:
                        self.assertEqual((result.returncode, result.stdout), (0, b"1\n"))
                    self.assertEqual(fingerprints(self.store), reference)
                    with self.writer() as (peer, _):
                        self.retry(peer, SPAN + 1)

    def test_failed_or_interrupted_segment_sync_keeps_acknowledged_history(self):
        for mode in SYNC_MODES:
            short = mode in SCALED_MODES
            for position, offset in enumerate(self.sync_offsets(mode, short), 1):
                for action in ("B", "A", "E"):
                    fault = f"{position}{action}"
                    with self.subTest(mode=mode, offset=offset, fault=fault):
                        for path in self.store.iterdir():
                            path.unlink()
                        with self.writer() as (peer, _):
                            self.append(peer, 1, SPAN + 1)
                            before = fingerprints(self.store)
                            self.sync_trace(mode, short=short, fault=fault)
                            # Only the unpublished segment may have appeared.
                            after = fingerprints(self.store)
                            del after["s0000000000000001"]
                            self.assertEqual(after, before)
                            self.append(peer, SPAN + 2, SPAN + 2)
                        # Restart from the intact journal and then from PAX.
                        with self.writer() as (peer, _):
                            self.verify_view(peer, SPAN + 2)
                            self.retry(peer, SPAN + 2)
                            self.sync_trace(mode, short=short)
                            self.assertFalse(self.journal(1).exists())
                        with self.writer() as (peer, _):
                            self.verify_view(peer, SPAN + 2)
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
        high = SLOTS * SPAN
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

    def test_interrupted_pin_narrowing_cannot_enable_early_reclamation(self):
        for fault in ("NB", "NA", "NE"):
            with self.subTest(fault=fault):
                for path in self.store.iterdir():
                    path.unlink()
                with self.writer() as (peer, _):
                    self.append(peer, 1, SPAN)
                result = subprocess.run([reader_gate], cwd=self.root, input=b"R", capture_output=True,
                                        env=dict(os.environ, CB_GENERATION_FAULT=fault), timeout=10)
                self.assertEqual((result.stdout, result.stderr), (b"", fault.encode()))
                self.assertEqual(result.returncode, 3 if fault == "NE" else -signal.SIGKILL)
                marker = self.store / "PIN.00"
                if fault == "NE":
                    self.assertFalse(marker.exists())
                elif fault == "NB":
                    self.assertEqual(marker.read_bytes(), b"")
                else:
                    self.assertEqual(self.pins(), [1])
                self.export(1)
                self.assertEqual(self.journal(1).exists(), fault != "NE")
                if fault != "NE":
                    # subprocess.run has reaped the failed reader.
                    marker.unlink()
                    self.export(0)
                self.assertFalse(self.journal(1).exists())
                with self.held_snapshot(SPAN):
                    pass

    def test_paced_export_preserves_active_progress_and_snapshot(self):
        with self.writer() as (peer, _):
            self.append(peer, 1, SPAN)
            with self.held_snapshot(SPAN):
                started = monotonic_ns()
                self.export(1, paced)
                elapsed = monotonic_ns() - started
                # One physical page is charged even for the short fixture.
                # This lower bound includes startup, so it only detects a
                # violation. A slow host alone cannot prove effective pacing.
                self.assertGreaterEqual(elapsed, 256 * WIDTH * 8 * 1_000_000_000 // (96 * 1024**2))
                self.assertTrue(self.journal(1).is_file())
                self.append(peer, SPAN + 1, 2 * SPAN)
                self.export(2, paced)
                self.assertFalse(self.journal(2).exists())
                self.retry(peer, 2 * SPAN)
            self.export(0, paced)
            self.assertFalse(self.journal(1).exists())
            self.validate_checkpoint(1)
            self.validate_checkpoint(2)

    def verify_view(self, peer, high, started=False):
        if not started:
            peer.sendall(LIVE)
            self.assertEqual(receive(peer), (len(latest(high)), high))
        expected = b"".join(packet(*row) for row in latest(high))
        output = bytearray()
        while len(output) < len(expected):
            part = peer.recv(len(expected) - len(output))
            self.assertTrue(part, "incomplete live response")
            output.extend(part)
        self.assertTrue(output == expected, "live snapshot differs from durable records")

    def test_live_snapshot_includes_unsealed_versions_and_keeps_cold_keys(self):
        with (patch.dict(os.environ, CB_HOLD_VIEW="1"),
              self.writer(writer_gate) as (peer, _), connect(peer) as view):
            self.verify_view(view, 0)
            self.append(peer, 1, SPAN + 1)
            view.sendall(LIVE[:15])
            self.assertFalse(select.select([view], [], [], 0)[0])
            view.sendall(LIVE[15:])
            self.assertEqual(receive(view), (4, SPAN + 1))
            self.append(peer, SPAN + 2, SPAN * 2 + 1)
            self.export(1)
            self.export(2)
            peer.sendall(LIVE)
            self.assertEqual(receive(peer), (65, SPAN * 2 + 1))
            self.verify_view(view, SPAN + 1, started=True)
            self.verify_view(peer, SPAN * 2 + 1)
            with self.held_snapshot(SPAN * 2):
                self.retry(peer, SPAN * 2 + 1)
        with self.writer() as (peer, _):
            self.verify_view(peer, SPAN * 2 + 1)
            self.retry(peer, SPAN * 2 + 1)
            self.append(peer, SPAN * 2 + 2, SPAN * 2 + 2)
            self.verify_view(peer, SPAN * 2 + 2)

    def test_live_snapshot_waits_for_durable_publication(self):
        trace = self.root / "trace"
        children = []
        with patch.dict(os.environ, CB_GENERATION_FAULT="SP"), trace.open("wb") as sink:
            with self.writer(writer_gate, on_start=children.append, stderr=sink) as (peer, _), connect(peer) as view:
                self.verify_view(view, 0)
                peer.sendall(packet(0, 1))
                try:
                    wait_stopped(children[0])
                    view.sendall(LIVE)
                    self.assertFalse(select.select([view, peer], [], [], 0)[0])
                finally:
                    children[0].send_signal(signal.SIGCONT)
                self.assertEqual(receive(peer), (1, 1))
                self.assertEqual(receive(view), (1, 1))
                self.verify_view(view, 1, started=True)
        self.assertEqual(trace.read_bytes(), b"SP")

    def check_recycled_active(self, generation):
        retired = generation - SLOTS
        sizes, seals = [0] * SLOTS, [0] * SLOTS
        slot = (generation - 1) % SLOTS
        sizes[slot] = retired
        seals[slot] = checksum(b"".join((self.store / f"m{i:016x}").read_bytes()
                                        for i in range(1, retired + 1)))
        for gen in range(retired + 1, generation):
            window = list(rows(gen * SPAN))[-SPAN:]
            groups = [group(row[2], [packet(*row)]) for row in window]
            sizes[(gen - 1) % SLOTS] = sum(map(len, groups))
            seals[(gen - 1) % SLOTS] = checksum(b"".join(item[:24] + item[-20:] for item in groups))
        body = struct.pack("<36Q", 0x31474243, 2, SPAN, generation, *sizes, *seals)
        self.assertEqual((self.store / "ACTIVE").read_bytes(), body + word(checksum(body)))

    def test_repeated_recycling_retains_lsn_ancestry_and_cold_key_retries(self):
        boundary = SLOTS * SPAN
        with self.writer() as (peer, _):
            self.append(peer, 1, boundary)
            self.append_capacity(peer, boundary)
            with self.held_snapshot(boundary - SPAN):
                self.export(1)
                self.assertTrue(self.journal(1).exists())
                self.append(peer, boundary + 1, boundary + SPAN)
                self.check_recycled_active(SLOTS + 1)
                self.append_capacity(peer, boundary + SPAN)
                self.export(2)
                self.append(peer, boundary + SPAN + 1, boundary + SPAN + 1)
                self.check_recycled_active(SLOTS + 2)
            self.export(3)
            for gen in range(1, 4):
                self.assertFalse(self.journal(gen).exists())
            self.retry(peer, boundary + SPAN + 1)
        with self.writer() as (peer, _):
            self.verify_view(peer, boundary + SPAN + 1)
            self.append(peer, boundary + SPAN + 2, boundary + 2 * SPAN + 1)
            self.check_recycled_active(SLOTS + 3)
            self.retry(peer, boundary + 2 * SPAN + 1)
        # Recomputed record checksums cannot conceal a changed retired seal.
        manifest = self.store / "m0000000000000001"
        original = manifest.read_bytes()
        body = flip(original[:56], 40)
        manifest.write_bytes(body + word(checksum(body)))
        self.refuse(online)
        manifest.write_bytes(original)
        with self.held_snapshot(boundary + 2 * SPAN):
            pass

    def test_interrupted_slot_recycle_keeps_first_and_last_generations(self):
        high = SLOTS * SPAN
        for fault in ("RB", "RA", "RE"):
            with self.subTest(fault=fault):
                for path in self.store.iterdir():
                    path.unlink()
                trace = self.root / "trace"
                children = []
                status = 3 if fault == "RE" else -signal.SIGKILL
                response = None
                with patch.dict(os.environ, CB_GENERATION_FAULT=fault), trace.open("wb") as sink:
                    with self.assertRaisesRegex(RuntimeError, f"server exited with {status}$"):
                        with self.writer(writer_gate, on_start=children.append, stderr=sink) as (peer, _):
                            self.append(peer, 1, high - 1)
                            self.export(1)
                            self.assertFalse(self.journal(1).exists())
                            peer.sendall(packet(*list(rows(high))[-1][:2]))
                            children[0].wait(timeout=10)
                            response = drain(peer)
                self.assertEqual(response, b"")
                self.assertEqual(trace.read_bytes(), fault.encode())
                if status < 0:
                    (self.store / "VERSIONS.WRITER").unlink()
                with self.writer() as (peer, _):
                    self.retry(peer, high)
                    self.append(peer, high + 1, high + 1)
                    self.check_recycled_active(SLOTS + 1)
                    self.verify_view(peer, high + 1)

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
    reader_gate = out / "pinned_current/gate"
    paced = out / "paced_generation/program"
    native_main(argv=[__file__])
