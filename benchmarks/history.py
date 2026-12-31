# SPDX-License-Identifier: Apache-2.0
"""Stream committed wide updates through the indexed Column loader during scheduled reads."""

from hashlib import sha256
import struct
import subprocess
from time import perf_counter_ns

from chunk_flush import INDEX, SEGMENT, TIMEOUT_NS, schedule, snapshot, waves
from tempfile import TemporaryDirectory
from pathlib import Path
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


# Successive comparisons change a single part of the pipeline.
MODES = (
    ("Shared CPU", "archive", "loader"),
    ("Worker CPU", "archive", "loader"),
    ("32-row exporter", "blocked", "loader"),
    ("32-row transpose", "blocked", "sliced"),
    ("Paced export", "paced", "sliced"),
)


def collect(work, source, compiler, bins, profile, plan):
    # The foreground snapshot is immutable and independent of the history
    # destination. The source is the just-measured 64-peer writer's WAL.
    prepare(work, bins["loader"], profile)
    results = []
    for label, exporter, loader in MODES:
        cpu = plan["server"] if label == "Shared CPU" else plan["worker"]
        with TemporaryDirectory(dir=work) as directory:
            result = measure(work, source, compiler, bins, profile, directory, cpu, exporter, loader)
        results.append(dict(result, mode=label, cpu=cpu))
    return results


def measure(work, source, compiler, bins, profile, directory, cpu, exporter, importer):
    target = Path(directory)
    oracle = answers(profile)
    def command(name):
        return ["taskset", "-c", str(cpu), bins[name]]

    with serve(compiler, bins["server"], work) as (peer, _):
        warmup = [warm(peer, column(0, 0))]
        require(warmup == [oracle[column(0, 0)]], "incorrect pre-archive query")
        start = perf_counter_ns()
        with subprocess.Popen(command(exporter), cwd=source, stdout=subprocess.PIPE) as archive:
            try:
                with subprocess.Popen(command(importer), cwd=target,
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
    result = subprocess.check_output(command("reader"), cwd=target,
                                     input=struct.pack("<H", FULL), timeout=120)
    busy = dict(warmup=warmup, streams=[stream], **evidence(warmup, [stream]))
    return dict(elapsed_ns=elapsed, ack=ack, store=snapshot(target), readback=result.decode(),
                control=control, busy=busy)


def validate(data, count, profile, digest, answer):
    elapsed = data["elapsed_ns"]
    require(type(elapsed) is int and 0 < elapsed <= TIMEOUT_NS and data["ack"] == "1\n",
            "missing version archive publication")
    if data["mode"] == "Paced export":
        # Both WAL passes share a deadline. Only the last slab has no successor.
        rate = 256 * 1024**2
        span = (32 * (20 + 8 * COLUMNS) * 10**9 + rate - 1) // rate
        require(elapsed >= (2 * count // 32 - 1) * span, "archive exceeded WAL admission budget")
    store = data["store"]
    files = {"MANIFEST": 104, SEGMENT: 80 + count * 8 * COLUMNS, INDEX: 68 + 4 * COLUMNS}
    check_hashes(store["sha256"], files)
    require(store["files"] == files and store["sha256"][SEGMENT] == digest and data["readback"] == answer,
            "PAX bytes or read-back differ from committed updates")
    raw = bytes.fromhex(store["manifest"])
    require(len(raw) == 104 and sha256(raw).hexdigest() == store["sha256"]["MANIFEST"], "bad archive manifest")
    fields = struct.unpack("<13Q", raw)
    require(fields[:11] == (0x314D4243, 1, 1, 1, 1, 0, COLUMNS, 1, 1, 1, count)
            and checksum(fields[:-1]) == fields[-1], "incorrect archive history")
    oracle = answers(profile)
    for key in ("busy", "control"):
        report(data[key], 1, waves(elapsed), oracle)
    busy = data["busy"]
    overlap = sum(s["send_ns"] < elapsed for s in busy["streams"][0])
    require(overlap > 0, "no requests submitted during archive")
    base = data["control"]["latency"]["p99_ns"]
    loaded = busy["latency"]["p99_ns"]
    verdict = "Met" if loaded * 100 < base * 115 else "Missed"
    return (f"| {data['mode']} | {data['cpu']} | {elapsed/1e9:.2f} | {overlap:,} | "
            f"{base/1e6:.3f} | {loaded/1e6:.3f} | {(loaded/base-1)*100:+.1f}% | {verdict} |")


def render(results, samples, profile, plan):
    digest, answer = model(samples)
    lines = ["### Selective reads during WAL export to PAX", "",
             "| Change | CPU | Export s | Reads sent during export | Idle p99 ms | Busy p99 ms | Change | <15% |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |"]
    for entry, (label, _, _) in zip(results, MODES, strict=True):
        cpu = plan["server"] if label == "Shared CPU" else plan["worker"]
        require(entry["mode"] == label and type(entry["cpu"]) is int and entry["cpu"] == cpu,
                "unexpected archive mode or CPU")
        require(entry["store"] == results[0]["store"], "archive outputs differ")
        lines.append(validate(entry, len(samples), profile, digest, answer))
    lines += ["", f"All five pipelines exported the same {len(samples):,} versions, with matching segment, "
              "index and manifest hashes and strict read-back. The server serves one scheduled query every "
              "5 ms on a separate pinned snapshot. Each export is followed by an equal-count idle control.",
              "", "Rows are cumulative changes in fixed order. The first run shares the server CPU. "
              "The second uses the selected worker CPU. The third batches both WAL passes. The fourth "
              "transposes the input in 32-row slices. The last also limits WAL input to 256 MiB/s. "
              "This is a logical input budget. Device writes and scheduler delays vary. The WAL is retained."]
    return "\n".join(lines)
