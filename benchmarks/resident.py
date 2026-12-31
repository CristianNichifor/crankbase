# SPDX-License-Identifier: Apache-2.0
"""Paired CLI and loopback projections, plus durable acknowledgements on a Row pipe."""

import argparse
from contextlib import contextmanager
import hashlib
import itertools
import shutil
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile
from time import perf_counter_ns

from mvp import COLUMNS, PROFILES, ROOT, host, projected, revision
from row import workload
from session import read_u64, stop_session, verify_store
from test_row import word
from trials import replace_once

REPEATS = 36
REQUEST = struct.pack("<H", COLUMNS - 1)


def build_control(compiler, work):
    """Same server, but use the fresh CLI's four-bit CRC on every stripe."""
    src = work / "control-src"
    src.mkdir()
    for path in (ROOT / "engine/column").glob("*.crk"):
        shutil.copyfile(path, src / path.name)
    replace_once(src / "server.crk", "checks, column as usize, table)",
                 "checks, column as usize, table[0..0])")
    out = work / "control"
    subprocess.run([sys.executable, compiler / "crank", "build", src / "server.crk",
                    "--target", "native", "--release", "--memory-limit", "4MiB", "-o", out],
                   check=True, stdout=sys.stderr, timeout=180)
    return out / "program"


@contextmanager
def serve(compiler, binary, root):
    # Use the pinned compiler's loopback grant helper with the prebuilt
    # release executable. The source launcher uses different compiler flags.
    sys.path.insert(0, str(compiler.resolve()))
    try:
        from tools.connected_stream import _listen
    finally:
        sys.path.pop(0)
    family, address, _ = _listen.local_endpoint("127.0.0.1:0")
    with _listen.bound_listener(family, address, 0, 4) as listener:
        port = listener.getsockname()[1]
        ranges = _listen.peer_ranges(["127.0.0.0/8"], address)
        grant = _listen.grant_text(listener.fileno(), 4, address, port, ranges, 4)
        start = perf_counter_ns()
        child = _listen.start(binary, [], root, listener, grant, _listen.SERVER_VARIABLE)
        listener.close()
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=15) as peer:
                peer.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                yield peer, start
        finally:
            if child.poll() is None:
                child.terminate()
            try:
                status = child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
                raise
            if status:
                raise RuntimeError(f"server exited with {status}")


def prepare(work, loader, profile):
    folder = work / "store"
    folder.mkdir()
    subprocess.run([sys.executable, ROOT / "benchmarks/mvp.py", "--generate", "--profile", profile],
                   cwd=work, check=True, timeout=120)
    for batch in (1, 2):
        with (work / f"batch-{batch}").open("r+b") as stream:
            stream.write(b"CBI1")
            stream.seek(0)
            output = subprocess.check_output([loader], cwd=folder, stdin=stream, timeout=180)
            if output != f"{batch}\n".encode():
                raise ValueError("load was not acknowledged")
    return folder


def projections(work, compiler, bins, profile):
    folder = prepare(work, bins["loader"], profile)
    answer = projected(PROFILES[profile] + 1, COLUMNS - 1)
    binary = struct.pack("<6Q", *map(int, answer.splitlines()))

    def fresh():
        start = perf_counter_ns()
        output = subprocess.check_output([bins["selective"]], cwd=folder, input=REQUEST, timeout=15)
        elapsed = perf_counter_ns() - start
        if output != answer:
            raise ValueError("fresh projection differs from oracle")
        return elapsed

    def query(peer):
        start = perf_counter_ns()
        peer.sendall(REQUEST)
        output = bytearray()
        while len(output) < len(binary):
            part = peer.recv(len(binary) - len(output))
            if not part:
                raise EOFError("incomplete projection reply")
            output.extend(part)
        elapsed = perf_counter_ns() - start
        if output != binary:
            raise ValueError("server projection differs from oracle")
        return elapsed

    data = {"answer": answer.decode(), "cli_ns": [], "control_ns": [], "tcp_ns": []}
    with serve(compiler, bins["server"], work) as (peer, start):
        query(peer)
        data["start_to_first_ns"] = perf_counter_ns() - start
        with serve(compiler, bins["control"], work) as (control, first):
            query(control)
            data["control_start_ns"] = perf_counter_ns() - first
            data["first_cli_ns"] = fresh()
            calls = {"cli_ns": fresh, "control_ns": lambda: query(control), "tcp_ns": lambda: query(peer)}
            for _ in range(REPEATS // 6):
                for order in itertools.permutations(calls):
                    for key in order:
                        data[key].append(calls[key]())
    return data


def write_trial(work, writer, size):
    frames = [data for _, data in workload(128)]
    folder = work / f"row-{size}"
    folder.mkdir()
    times = []
    replies = []
    before = perf_counter_ns()
    proc = subprocess.Popen([writer], cwd=folder, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0,
                            stderr=subprocess.PIPE)
    with proc:
        try:
            for offset in range(0, len(frames), size):
                data = b"".join(word(len(f)) + f for f in frames[offset:offset + size])
                start = perf_counter_ns() if offset else before
                if proc.stdin.write(data) != len(data):
                    raise ValueError("short pipeline write")
                group = [read_u64(proc) for _ in range(size)]
                times.append(perf_counter_ns() - start)
                replies.extend(group)
            stop_session(proc)
        finally:
            if proc.poll() is None:
                proc.kill()
    return {"size": size, "ack_ns": times, "replies": replies, "store": verify_store(folder, frames, 128)}


def wide_trial(work, writer):
    folder = work / "wide"
    folder.mkdir()
    times = []
    wal = bytearray()
    for i in range(1, REPEATS + 2):
        data = struct.pack("<4sHHIQ", b"CBH1", COLUMNS, 0, 1, i) + word(i) * COLUMNS
        start = perf_counter_ns()
        output = subprocess.check_output([writer], cwd=folder, input=data, timeout=30)
        times.append(perf_counter_ns() - start)
        if output != f"{i}\n".encode():
            raise ValueError("incorrect Hybrid acknowledgement")
        wal.extend(data)
    if (folder / "HYBRID.WAL").read_bytes() != wal:
        raise ValueError("wide-row WAL mismatch")
    return {"ack_ns": times, "wal_bytes": len(wal)}


def stats(samples):
    if not samples or any(type(n) is not int or n <= 0 for n in samples):
        raise ValueError("bad latency sample")
    ordered = sorted(samples)
    return [ordered[(len(samples) * p - 1) // 100] / 1e6 for p in (50, 95, 99)]


def render(data):
    from writers import groups
    reads = data["projections"]
    if reads["answer"].encode() != projected(PROFILES[data["profile"]] + 1, COLUMNS - 1):
        raise ValueError("bad projection receipt")
    lines = ["## Resident latency", "",
             "| Path | Samples | p50 ms | p95 ms | p99 ms |", "| --- | ---: | ---: | ---: | ---: |"]

    def add(name, values, n):
        if len(values) != n:
            raise ValueError("missing samples")
        values_ms = " | ".join(f"{v:.3f}" for v in stats(values))
        lines.append(f"| {name} | {n} | {values_ms} |")

    add("Fresh selective process", reads["cli_ns"], REPEATS)
    add("Loopback · same CRC as CLI", reads["control_ns"], REPEATS)
    add("Loopback · eight-byte CRC", reads["tcp_ns"], REPEATS)
    single, pipeline = data["writes"]
    if single["store"] != pipeline["store"]:
        raise ValueError("Row stores differ")
    for size, trial in ((1, single), (4, pipeline)):
        if len(trial["replies"]) != 128 or trial["size"] != size or any(trial["replies"][i-1] != i for i in range(size, 129, size)):
            raise ValueError("incorrect durable sequence")
        count = groups(trial["replies"], size)
        add(f"Row pipe · {size} per send · {count} commits", trial["ack_ns"][1:], 128 // size - 1)
    if data["wide"]["wal_bytes"] != (REPEATS + 1) * (20 + COLUMNS * 8):
        raise ValueError("Hybrid WAL length differs from the submitted rows")
    add("Hybrid · one wide row per process", data["wide"]["ack_ns"][1:], REPEATS)
    lines += ["", f"Server launch through first answer took {reads['start_to_first_ns']/1e6:.3f} ms. "
              "Steady reads balance all six orders on the same files after one warm-up per path. "
              "The difference includes process, metadata, transport and output encoding costs.", "",
              "Row samples time a send through its last durable reply after one initial send. "
              "Each frame writes one key/value pair. Four requests share a send. These timings exclude "
              "client batching. Hybrid includes startup, revalidation, sync and exit per 1,500-column row after one initial append. No writes use TCP. With 31 or 36 samples p99 is the maximum.", ""]
    return "\n".join(lines)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compiler", type=Path, required=True)
    parser.add_argument("--bin-dir", type=Path, required=True)
    parser.add_argument("--profile", choices=PROFILES, default="smoke")
    parser.add_argument("--receipt", type=Path, required=True)
    args = parser.parse_args()
    binaries = {name: args.bin_dir.resolve() / name / "program" for name in
                ("server", "loader", "selective", "automatic", "hybrid")}
    cpu = min(os.sched_getaffinity(0))
    os.sched_setaffinity(0, {cpu})
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        binaries["control"] = build_control(args.compiler, base)
        result = {"engine": revision(ROOT), "compiler": revision(args.compiler), "host": host(base),
                  "profile": args.profile, "cpu": cpu,
                  "binary_sha256": {k: hashlib.sha256(v.read_bytes()).hexdigest() for k, v in binaries.items()},
                  "projections": projections(base, args.compiler, binaries, args.profile),
                  "wide": wide_trial(base, binaries["hybrid"]),
                  "writes": [write_trial(base, binaries["automatic"], n) for n in (1, 4)]}
    report = render(result)
    args.receipt.write_text(json.dumps(result, indent=2) + "\n")
    print(report)
