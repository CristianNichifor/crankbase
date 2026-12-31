# SPDX-License-Identifier: Apache-2.0
"""Checkpoint the measured CBJ2 store, then cross its sealed LSN and restart."""

from hashlib import file_digest, sha256
import struct
import subprocess
from time import perf_counter_ns

from journal_load import files, PEERS
from latency import worker_command
from resident import serve
from stress import HEADER, REPLY
from summary import require
from sustained import packet
from test_journal64 import group
from test_row import checksum
from test_row_server import receive


def digest(data):
    return sha256(data).hexdigest()


def current(work, bins):
    return digest(subprocess.check_output(worker_command(bins["journal_current"]), cwd=work, timeout=180))


def split_exports(work, bins):
    # Stream each CBI1 batch through the driver without buffering a chunk.
    hashes = []
    for key in ("journal_sealed", "journal_tail"):
        with subprocess.Popen(worker_command(bins[key]), cwd=work, stdout=subprocess.PIPE) as child:
            hashes.append(file_digest(child.stdout, "sha256").hexdigest())
            require(child.wait(timeout=30) == 0, "CBJ2 history export failed")
    return hashes


def collect(work, compiler, bins, endurance):
    folder = work / "store"
    rounds = endurance["observation"]["waves"]
    rss = work / "rotate.rss"
    before = current(work, bins)
    start = perf_counter_ns()
    result = subprocess.check_output(["/usr/bin/time", "-f", "%M", "-o", rss,
                                      *worker_command(bins["rotate"])], cwd=work, timeout=240)
    elapsed = perf_counter_ns() - start
    sealed = files(folder)
    head = (folder / "CBJ2.MANIFEST").read_bytes()
    after = current(work, bins)
    replies = bytearray()
    for version in (rounds, rounds + 1):
        with serve(compiler, bins["journal_server"], work, places=1) as (peer, _):
            peer.settimeout(120)
            for key in range(PEERS):
                peer.sendall(packet(key, version if key == 0 else rounds))
                replies.extend(REPLY.pack(*receive(peer)))
            if version == rounds:
                peer.sendall(packet(0, rounds + 1))
                replies.extend(REPLY.pack(*receive(peer)))
    latest = current(work, bins)
    exports = split_exports(work, bins)
    return dict(elapsed_ns=elapsed, peak_rss_kib=int(rss.read_text()), sealed_up_to_lsn=int(result),
                manifest=head.hex(), sealed=sealed, resumed=files(folder), replies=replies.hex(),
                current_sha256=[before, after, latest], export_sha256=exports)


def render(data, endurance):
    from journal_oracle import pax
    observed = endurance["observation"]
    samples = observed["samples"]
    rows = len(samples)
    rounds = observed["waves"]
    hashes, segment_checksum = pax(samples)
    body = struct.pack("<7Q", 0x31524243, 1, rows, segment_checksum, observed["journal_bytes"],
                       endurance["ancestry_digest"], observed["metrics"]["commits"])
    head = body + struct.pack("<Q", checksum(body))
    require(data["manifest"] == head.hex() and data["sealed_up_to_lsn"] == rows,
            "wrong sealed LSN or ancestry")
    hashes.update({"CBJ2.MANIFEST": digest(head), "JOURNAL.NEXT": digest(head)})
    require(data["sealed"] == hashes, "unexpected checkpoint files or retained journal")
    first = rows + 1
    record = packet(0, rounds + 1, first)
    hashes["JOURNAL.NEXT"] = digest(head + group(first, [record]))
    require(data["resumed"] == hashes, "unexpected post-checkpoint bytes")
    sequences = [s["sequence"] for s in samples[-PEERS:]]
    before = digest(b"".join(packet(k, rounds, seq) for k, seq in enumerate(sequences)))
    after = digest(record + b"".join(packet(k, rounds, sequences[k]) for k in range(1, PEERS)))
    sealed = sha256(HEADER.pack(b"CBI1", 1500, 0, rows, 1))
    for slot in sorted(range(rows), key=lambda i: samples[i]["sequence"]):
        sealed.update(packet(slot % PEERS, slot // PEERS + 1)[HEADER.size:])
    tail = digest(HEADER.pack(b"CBI1", 1500, 0, 1, 2) + record[HEADER.size:])
    require(data["export_sha256"] == [sealed.hexdigest(), tail], "split history export differs")
    require(data["current_sha256"] == [before, before, after], "wrong current keys across rotation")
    replies = b"".join(REPLY.pack(seq, rows) for seq in sequences) + REPLY.pack(first, first)
    replies += b"".join(REPLY.pack(seq, first) for seq in [first, *sequences[1:]])
    require(data["replies"] == replies.hex(), "wrong sequence or retry after rotation")
    require(all(type(data[k]) is int and data[k] > 0 for k in ("elapsed_ns", "peak_rss_kib")),
            "invalid rotation resource sample")
    return "\n".join(["### Offline CBJ2 checkpoint and restart", "",
        "| Sealed LSN | Next LSN | Rotation ms | Peak RSS MiB | Journal reclaimed MiB |",
        "| ---: | ---: | ---: | ---: | ---: |",
        f"| {rows:,} | {first:,} | {data['elapsed_ns']/1e6:.3f} | {data['peak_rss_kib']/2**10:.2f} | "
        f"{observed['journal_bytes']/2**20:.2f} |", "",
        "The writer stopped before rotation. Time covers the checkpoint command including process startup. "
        "Reclaimed bytes count the removed journal only. PAX and index hashes matched the scheduled history. "
        "All 64 latest retries matched before the new write and again after restart. "
        "Both CBI1 exports preserved the full history in LSN order."])
