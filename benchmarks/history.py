# SPDX-License-Identifier: Apache-2.0
"""Stream committed wide updates through the indexed Column loader during scheduled reads."""

from hashlib import sha256
import struct
import subprocess
from time import perf_counter_ns

from chunk_flush import INDEX, SEGMENT, TIMEOUT_NS, schedule, snapshot, waves
from latency import worker_command
from mvp import COLUMNS, FULL
from read_load import answers, column, evidence, report, trial, warm
from resident import prepare, serve
from summary import require
from test_store import checksum
from writers import check_hashes


def model(samples):
    # All keys are below the predicate threshold. Build the expected PAX
    # bytes independently in commit order, retaining at most one page.
    count = len(samples)
    require(0 < count <= 65536 and count % 256 == 0, "archive needs complete pages")
    rows = [None] * count
    for i, sample in enumerate(samples):
        seq = sample["sequence"]
        require(type(seq) is int and 1 <= seq <= count and rows[seq-1] is None, "invalid version order")
        rows[seq-1] = (i % 64, 1 + i // 64)
    digest = sha256(struct.pack("<10Q", 0x31534243, 1, 1, 1, 1, 0, COLUMNS, 1, 1, count))
    suffix = b"".join(struct.pack("<Q", c) * 256 for c in range(2, COLUMNS))
    total = sum(range(2, COLUMNS)) * count
    weighted = sum(c * (c+1) for c in range(2, COLUMNS)) * count
    for start in range(0, count, 256):
        keys, versions = zip(*rows[start:start+256], strict=True)
        digest.update(struct.pack("<256Q", *keys))
        digest.update(struct.pack("<256Q", *versions))
        digest.update(suffix)
        total += sum(keys) + sum(versions)
        weighted += sum(keys) + 2 * sum(versions)
    answer = "".join(f"{n}\n" for n in (count, COLUMNS, 1, count // 256, count, total, weighted))
    return digest.hexdigest(), answer


def collect(work, source, compiler, bins, profile):
    # The foreground snapshot is immutable and independent of the history
    # destination. The source is the just-measured 64-peer writer's WAL.
    prepare(work, bins["loader"], profile)
    target = work / "history"
    target.mkdir()
    oracle = answers(profile)
    with serve(compiler, bins["server"], work) as (peer, _):
        warmup = [warm(peer, column(0, 0))]
        require(warmup == [oracle[column(0, 0)]], "incorrect pre-archive query")
        start = perf_counter_ns()
        with subprocess.Popen(worker_command(bins["archive"]), cwd=source, stdout=subprocess.PIPE) as archive:
            try:
                with subprocess.Popen(worker_command(bins["loader"]), cwd=target,
                                      stdin=archive.stdout, stdout=subprocess.PIPE) as loader:
                    archive.stdout.close()
                    try:
                        elapsed, stream = schedule(peer, oracle, start, loader)
                        require(loader.returncode == 0 and archive.wait(timeout=10) == 0,
                                "version history pipeline failed")
                        ack = loader.stdout.read().decode("ascii")
                    finally:
                        if loader.poll() is None:
                            loader.kill()
            finally:
                if archive.poll() is None:
                    archive.kill()
        control = trial([peer], waves(elapsed), oracle)
    result = subprocess.check_output(worker_command(bins["reader"]), cwd=target,
                                     input=struct.pack("<H", FULL), timeout=120)
    busy = dict(warmup=warmup, streams=[stream], **evidence(warmup, [stream]))
    return dict(elapsed_ns=elapsed, ack=ack, store=snapshot(target), readback=result.decode(),
                control=control, busy=busy)


def render(data, samples, profile):
    elapsed = data["elapsed_ns"]
    require(type(elapsed) is int and 0 < elapsed <= TIMEOUT_NS and data["ack"] == "1\n",
            "missing version archive publication")
    digest, answer = model(samples)
    store = data["store"]
    files = {"MANIFEST": 104, SEGMENT: 80 + len(samples) * 8 * COLUMNS, INDEX: 68 + 4 * COLUMNS}
    check_hashes(store["sha256"], files)
    require(store["files"] == files and store["sha256"][SEGMENT] == digest and data["readback"] == answer,
            "PAX bytes or read-back differ from committed updates")
    raw = bytes.fromhex(store["manifest"])
    require(len(raw) == 104 and sha256(raw).hexdigest() == store["sha256"]["MANIFEST"], "bad archive manifest")
    fields = struct.unpack("<13Q", raw)
    require(fields[:11] == (0x314D4243, 1, 1, 1, 1, 0, COLUMNS, 1, 1, 1, len(samples))
            and checksum(fields[:-1]) == fields[-1], "incorrect archive history")
    oracle = answers(profile)
    lines = ["### Selective reads during WAL export to PAX", "",
             "| One client | Replies | Replies/s | p50 ms | p95 ms | p99 ms | Late replies | Max send lag ms |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for key in ("busy", "control"):
        lines.append(report(data[key], 1, waves(elapsed), oracle, key.title()))
    busy = data["busy"]
    overlap = sum(s["send_ns"] < elapsed for s in busy["streams"][0])
    require(overlap > 0, "no requests submitted during archive")
    base = data["control"]["latency"]["p99_ns"]
    loaded = busy["latency"]["p99_ns"]
    verdict = "met" if loaded * 100 < base * 115 else "missed"
    lines += ["", f"After the 64-client run, {len(samples):,} committed versions streamed from one WAL "
              f"into a {files[SEGMENT]:,}-byte indexed PAX segment in {elapsed/1e6:.2f} ms. "
              f"{overlap:,} queries were sent before loader exit. Arrival p99 changed by "
              f"{(loaded/base-1)*100:+.2f}% and {verdict} the below-15% target.",
              "", "The loader and exporter share a worker CPU. A separate pinned Column snapshot serves "
              "queries every 5 ms, followed by an equal-length control. The model checks physical segment "
              "bytes in sequence order and a strict reopen. Historical versions stay in the WAL and archive. "
              "The archive does not resolve current values or reclaim storage."]
    return "\n".join(lines)
