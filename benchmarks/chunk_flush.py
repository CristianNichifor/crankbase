# SPDX-License-Identifier: Apache-2.0
"""Pair pinned loopback queries with a durable CBI1 bulk load in a separate store."""

from hashlib import sha256
from pathlib import Path
from select import select
import struct
import subprocess
import sys
import tempfile
from time import perf_counter_ns

from ingest import sha
from latency import worker_command
from mvp import COLUMNS, FULL, HEADER, PROFILES, ROOT, ROW, expected, projected
from read_load import COLUMNS_READ, DRAIN_NS, PERIOD_NS, REPLY, column, evidence, report, trial, warm
from resident import serve
from test_store import checksum
from writers import check_hashes

TIMEOUT_NS = 60_000_000_000
SEGMENT = "s0000000000000001"
INDEX = "c0000000000000001"


def answers(rows):
    return {col: REPLY.pack(*map(int, projected(rows, col).splitlines())).hex() for col in COLUMNS_READ}


def waves(elapsed):
    return (elapsed + PERIOD_NS - 1) // PERIOD_NS


def schedule(peer, oracle, origin, process):
    # The loader writes its only reply after publication. Keep every slot due before
    # observing completion, including requests delayed beyond that observation.
    stream = []
    packet = bytearray()
    received = 0
    elapsed = None
    while elapsed is None or received < waves(elapsed):
        now = perf_counter_ns() - origin
        limit = TIMEOUT_NS if elapsed is None else waves(elapsed) * PERIOD_NS + DRAIN_NS
        if now >= limit:
            raise TimeoutError("bulk load or scheduled read drain exceeded its deadline")
        due = len(stream) * PERIOD_NS
        if due <= now and (elapsed is None or due < elapsed):
            col = column(len(stream), 0)
            send = perf_counter_ns() - origin
            peer.sendall(struct.pack("<H", col))
            stream.append(dict(column=col, due_ns=due, send_ns=send, deadline_ns=due + PERIOD_NS))
            due += PERIOD_NS
        wake = min(due, limit) if elapsed is None or due < elapsed else limit
        timeout = max(0, wake - (perf_counter_ns() - origin)) / 1e9
        ready, _, _ = select([peer, process.stdout] if elapsed is None else [peer], [], [], timeout)
        if process.stdout in ready:
            process.wait(timeout=5)
            elapsed = perf_counter_ns() - origin
        if peer in ready:
            part = peer.recv(REPLY.size - len(packet))
            if not part or received >= len(stream):
                raise ValueError("unexpected projection response during bulk load")
            packet.extend(part)
            if len(packet) == REPLY.size:
                end = perf_counter_ns() - origin
                sample = stream[received]
                sample.update(end_ns=end, missed=end > sample["deadline_ns"], reply=packet.hex())
                if sample["reply"] != oracle[sample["column"]]:
                    raise ValueError("bulk load projection differs from oracle")
                packet.clear()
                received += 1
    return elapsed, stream


def background(peer, oracle, request, command, folder):
    warmup = [warm(peer, column(0, 0))]
    if warmup != [oracle[column(0, 0)]]:
        raise ValueError("bulk load warm-up differs from oracle")
    with request.open("rb") as source:
        origin = perf_counter_ns()
        with subprocess.Popen(command, cwd=folder, stdin=source, stdout=subprocess.PIPE) as process:
            try:
                elapsed, stream = schedule(peer, oracle, origin, process)
                ack = process.stdout.read()
                if process.returncode or ack != b"1\n":
                    raise ValueError("bulk loader did not acknowledge generation 1")
            finally:
                if process.poll() is None:
                    process.kill()
    return dict(elapsed_ns=elapsed, ack=ack.decode(), warmup=warmup, streams=[stream],
                **evidence(warmup, [stream]))


def snapshot(folder):
    files = {path.name: path.stat().st_size for path in folder.iterdir()}
    return dict(files=files, sha256={name: sha(folder / name) for name in files},
                manifest=(folder / "MANIFEST").read_bytes().hex())


def collect(work, compiler, bins, profile):
    rows = PROFILES[profile]
    oracle = answers(rows)
    with tempfile.TemporaryDirectory(dir=work) as directory:
        root = Path(directory)
        pinned = root / "store"
        target = root / "adjacent"
        pinned.mkdir()
        target.mkdir()
        subprocess.run([sys.executable, ROOT / "benchmarks/mvp.py", "--generate", "--profile", profile],
                       cwd=root, check=True, timeout=120)
        request = root / "batch-1"
        with request.open("r+b", buffering=0) as source:
            if source.read(HEADER.size) != HEADER.pack(b"CBL1", COLUMNS, 0, rows, 1):
                raise ValueError("unexpected bulk load input")
            source.seek(0)
            source.write(b"CBI1")
            source.seek(0)
            command = worker_command(bins["loader"])
            if subprocess.check_output(command, cwd=pinned, stdin=source, timeout=120) != b"1\n":
                raise ValueError("pinned store load failed")
        with serve(compiler, bins["server"], root) as (peer, _):
            loaded = background(peer, oracle, request, command, target)
            control = trial([peer], waves(loaded["elapsed_ns"]), oracle)
        answer = subprocess.check_output(worker_command(bins["reader"]), cwd=target,
                                         input=struct.pack("<H", FULL), timeout=120)
        data = dict(profile=profile, period_ns=PERIOD_NS, input_bytes=request.stat().st_size,
                    background=loaded, control=control, pinned=snapshot(pinned), flushed=snapshot(target),
                    readback=answer.decode())
    render(data, profile)
    return data


def render(data, profile):
    rows = PROFILES[profile]
    if (data["profile"] != profile or type(data["period_ns"]) is not int or data["period_ns"] != PERIOD_NS
            or data["input_bytes"] != HEADER.size + rows * ROW.size or data["readback"] != expected(rows).decode()):
        raise ValueError("unexpected bulk load shape or strict read-back")
    files = {"MANIFEST": 104, SEGMENT: 80 + rows * ROW.size, INDEX: 68 + 4 * COLUMNS}
    store = data["flushed"]
    if store != data["pinned"] or store["files"] != files:
        raise ValueError("bulk load store differs from pinned input or expected layout")
    check_hashes(store["sha256"], files)
    manifest = bytes.fromhex(store["manifest"])
    if len(manifest) != files["MANIFEST"] or sha256(manifest).hexdigest() != store["sha256"]["MANIFEST"]:
        raise ValueError("invalid bulk load manifest digest")
    words = struct.unpack("<13Q", manifest)
    if (words[:11] != (0x314D4243, 1, 1, 1, 1, 0, COLUMNS, 1, 1, 1, rows)
            or words[-1] != checksum(words[:-1])):
        raise ValueError("invalid bulk load manifest")
    load, control = data["background"], data["control"]
    elapsed = load["elapsed_ns"]
    if type(elapsed) is not int or not 0 < elapsed <= TIMEOUT_NS or load["ack"] != "1\n":
        raise ValueError("missing bulk load interval or durable reply")
    count = waves(elapsed)
    oracle = answers(rows)
    lines = ["### Column reads during indexed bulk publication", "",
             "| One client | Replies | Replies/s | p50 ms | p95 ms | p99 ms | Late replies | Max send lag ms |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
             report(load, 1, count, oracle, "With load"), report(control, 1, count, oracle, "Control")]
    stream = load["streams"][0]
    overlaps = sum(sample["send_ns"] < elapsed for sample in stream)
    if not overlaps:
        raise ValueError("bulk loader and queries did not overlap")
    drain = max(0, stream[-1]["end_ns"] - elapsed)
    baseline = control["latency"]["p99_ns"]
    busy = load["latency"]["p99_ns"]
    verdict = "at or above" if 100 * busy >= 115 * baseline else "within"
    lines += ["", f"One CBI1 load of {rows:,} rows × {COLUMNS:,} columns took {elapsed/1e6:.3f} ms "
              f"from launch to observed exit. It published a {files[SEGMENT]:,}-byte PAX segment, "
              f"{files[INDEX]:,}-byte index and 104-byte manifest. File hashes matched the pinned "
              "store and a fresh strict reader matched the oracle.",
              "", f"{overlaps} of {count} requests were sent before observed exit. Replies drained "
              f"for {drain/1e6:.3f} ms beyond exit. The same connection then repeated the schedule "
              "without a loader. Latency includes driver delay from each 5 ms slot through reply. "
              f"Scheduled p99 changed by {(busy - baseline) * 100 / baseline:+.2f}% "
              f"({verdict} the +15% target). One fixed-order pair on a shared host measures "
              "interference across separate stores. The bulk loader consumes pregenerated input "
              "and performs no retirement or compaction."]
    return "\n".join(lines)
