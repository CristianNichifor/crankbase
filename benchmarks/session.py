# SPDX-License-Identifier: Apache-2.0
"""Measure grouped acknowledgements on a persistent Row writer session."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import random
import select
import struct
import subprocess
import sys
import tempfile
import time

from column import revision
from mvp import host
from row import build, workload
from session_summary import timing_stats, render
from test_row import checksum, expected_output, word

ROOT = Path(__file__).resolve().parents[1]
PROFILES = {"smoke": 16, "sample": 128}
GROUP_SIZES = (1, 4, 16)
SEED = 0xCB06
TIMEOUT = 30


def read_u64(process, timeout=TIMEOUT):
    data = bytearray()
    deadline = time.monotonic() + timeout
    while len(data) < 8:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([process.stdout], [], [], remaining)[0]:
            raise TimeoutError("session acknowledgement timed out")
        chunk = os.read(process.stdout.fileno(), 8 - len(data))
        if not chunk:
            raise ValueError(f"session exited before acknowledgement {process.poll()}")
        data.extend(chunk)
    return struct.unpack("<Q", data)[0]


def exchange(process, payload):
    if not 80 <= len(payload) <= 7040:
        raise ValueError(f"session payload length {len(payload)} is outside 80..7040")
    start = time.perf_counter_ns()
    packet = word(len(payload)) + payload
    if process.stdin.write(packet) != len(packet):
        raise OSError("short session request write")
    response = read_u64(process)
    return time.perf_counter_ns() - start, response


def stop_session(process):
    process.stdin.close()
    try:
        status = process.wait(timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
        raise TimeoutError("session did not exit after clean EOF")
    trailing = process.stdout.read()
    stderr = process.stderr.read()
    if status != 0 or trailing:
        raise ValueError(f"session ended with status {status}, trailing stdout {trailing!r}, stderr {stderr[:240]!r}")


def verify_reader(reader, folder, history, final_sequence):
    for key in range(16):
        answer = expected_output(history, key, final_sequence)
        run = subprocess.run([reader], cwd=folder, input=word(key) + word(final_sequence),
                             capture_output=True, timeout=TIMEOUT)
        if run.returncode != 0 or run.stdout != answer:
            raise ValueError(f"reader mismatch at key {key}, exit {run.returncode}")
    rng = random.Random(SEED ^ 0xA55A)
    for _ in range(6):
        snapshot = rng.randrange(final_sequence + 1)
        key = rng.randrange(16)
        answer = expected_output(history, key, snapshot)
        run = subprocess.run([reader], cwd=folder, input=word(key) + word(snapshot),
                             capture_output=True, timeout=TIMEOUT)
        if run.returncode != 0 or run.stdout != answer:
            raise ValueError(f"historical reader mismatch at key {key}, snapshot {snapshot}")


def verify_store(folder, frames, final_sequence):
    wal = (folder / "ROW.WAL").read_bytes()
    manifest = (folder / "ROW.MANIFEST").read_bytes()
    if wal != b"".join(frames) or len(manifest) != 48:
        raise ValueError("session WAL or manifest shape differs from expected frames")
    if struct.unpack_from("<QQQQQ", manifest) != (
        0x314D4252, 1, len(wal), final_sequence, checksum(wal),
    ) or struct.unpack_from("<Q", manifest, 40)[0] != checksum(manifest[:40]):
        raise ValueError("manifest does not describe the verified WAL")
    return {
        "wal_bytes": len(wal), "wal_sha256": hashlib.sha256(wal).hexdigest(),
        "manifest_bytes": len(manifest),
        "manifest_sha256": hashlib.sha256(manifest).hexdigest(),
    }


def one_group_size(session_binary, reader, work, frames, history, group_size):
    folder = work / f"group-{group_size}"
    folder.mkdir()
    first_start = time.perf_counter_ns()
    process = subprocess.Popen([session_binary], cwd=folder, stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
    groups = []
    new_times, retry_times = [], []
    try:
        for start in range(0, len(frames), group_size):
            payload_frames = frames[start:start + group_size]
            payload = b"".join(payload_frames)
            if start == 0:
                _, acknowledged = exchange(process, payload)
                new_ns = time.perf_counter_ns() - first_start
            else:
                new_ns, acknowledged = exchange(process, payload)
            seq_end = start + len(payload_frames)
            if acknowledged != seq_end:
                raise ValueError("session acknowledged the wrong sequence")
            new_times.append(new_ns)
            retry_ns, retry_ack = exchange(process, payload)
            if retry_ack != seq_end:
                raise ValueError("session retry acknowledged the wrong sequence")
            retry_times.append(retry_ns)
            groups.append({"first_sequence": start + 1, "last_sequence": seq_end,
                           "frame_count": len(payload_frames), "payload_bytes": len(payload),
                           "payload_sha256": hashlib.sha256(payload).hexdigest(),
                           "new_ack_ns": new_ns, "new_ack_sequence": acknowledged,
                           "retry_ns": retry_ns, "retry_sequence": retry_ack})
        stop_session(process)
    except BaseException:
        if process.poll() is None:
            process.kill()
            process.wait()
        raise
    finally:
        for stream in (process.stdin, process.stdout, process.stderr):
            stream.close()
    store = verify_store(folder, frames, len(frames))
    verify_reader(reader, folder, history, len(frames))
    warm = new_times[1:]
    total_payload = sum(len(item) for item in frames)
    total_new_ns = sum(new_times)
    return {
        "group_size": group_size, "frame_count": len(frames), "group_count": len(groups),
        "first_ack_ns": new_times[0], "warmed_ack_ns": timing_stats(warm),
        "retry_ns": timing_stats(retry_times), "total_payload_bytes": total_payload,
        "total_new_ack_ns": total_new_ns,
        "frames_per_second": len(frames) * 1e9 / total_new_ns,
        "groups": groups, "store": store, "reopened_queries": 22,
    }


def benchmark(compiler, profile, work):
    session_binary, session_build = build(compiler, work, "session")
    reader, reader_build = build(compiler, work, "reader")
    count = PROFILES[profile]
    history, frames = zip(*workload(count))
    frame_bytes = b"".join(frames)
    results = [one_group_size(session_binary, reader, work, frames, history, size)
               for size in GROUP_SIZES]
    return {
        "profile": profile, "seed": f"0x{SEED:04X}", "frames": count,
        "frame_size_bytes": len(frames[0]), "frames_sha256": hashlib.sha256(frame_bytes).hexdigest(),
        "engine": revision(ROOT), "compiler": revision(compiler), "host": host(work),
        "builds": {"session": session_build, "reader": reader_build},
        "payload_protocol": "u64 little-endian byte length followed by concatenated frames",
        "groups": results,
        "scope": "Persistent session acknowledgement time includes payload write, flush, and response read. First acknowledgement includes process startup. Reader checks run in fresh processes.",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compiler", required=True, type=Path, help="Crank checkout directory")
    parser.add_argument("--profile", choices=PROFILES, default="smoke")
    args = parser.parse_args()
    if platform.system() != "Linux":
        parser.error("requires Linux")
    with tempfile.TemporaryDirectory(prefix="cb-row-session-") as temporary:
        report = benchmark(args.compiler.resolve(), args.profile, Path(temporary))
        print(json.dumps(report, indent=2))
        print(render(report), file=sys.stderr)


if __name__ == "__main__":
    main()
