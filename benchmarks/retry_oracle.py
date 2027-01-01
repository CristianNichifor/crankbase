# SPDX-License-Identifier: Apache-2.0
"""Reconstruct exact CBJ2 history from scheduled replies and successful journal barriers."""

from bisect import bisect_right
import hashlib
import struct

import latency
from summary import require
from test_journal64 import group
from test_row import checksum


CLIENTS = 64
BUSY = 2**64 - 1
MAX_ATTEMPTS = 128
DEADLINE = 15_000_000_000
EVENT = struct.Struct("<4Q")
PERIOD = 10_000_000
FRAME = 12_020
PAYLOAD = struct.pack("<1498Q", *range(2, 1500))


def backoff(slot, attempt):
    # Reproducible, bounded jitter. Never move a later version ahead of
    # a retry. The logical arrival time stays fixed through all attempts.
    delay = 500_000 << min(attempt - 1, 4)
    return delay + (slot * 2654435761 + attempt * 2246822519) % delay


def frame(slot, sequence):
    version, key = divmod(slot, CLIENTS)
    return struct.pack("<4sHHIQQQ", b"CBU1", 1500, 0, 1, sequence, key, version + 1) + PAYLOAD


def attempts(samples, rows):
    replies = hashlib.sha256()
    ordered = [None] * rows
    refused = []
    latencies = []
    for slot, sample in enumerate(samples):
        due = slot // CLIENTS * PERIOD
        history = sample["attempts"]
        require(type(sample["due_ns"]) is int and sample["due_ns"] == due
                and 1 <= len(history) <= MAX_ATTEMPTS, "retry schedule differs")
        ready = due
        prior = 0
        if slot >= CLIENTS:
            last = samples[slot - CLIENTS]["attempts"][-1]
            ready = max(ready, last["end_ns"])
            prior = last["high"]
        for n, reply in enumerate(history, 1):
            sent, submitted, end, seq, high = (reply[k] for k in
                    ("send_ns", "submitted_ns", "end_ns", "sequence", "high"))
            require(all(type(v) is int for v in (sent, submitted, end, seq, high))
                    and ready <= sent <= submitted < end <= DEADLINE and prior <= high <= rows,
                    "invalid retry timestamps or durable watermark")
            require(0 <= seq <= BUSY, "invalid CBU1 response code")
            replies.update(struct.pack("<QQ", seq, high))
            if n < len(history):
                require(seq == BUSY, "retry after non-Busy response")
                refused.append(reply)
                ready = end + backoff(slot, n)
                prior = high
                continue
            require(prior < seq <= high and ordered[seq - 1] is None,
                    "unresolved attempt or duplicate mutation")
            ordered[seq - 1] = (slot, reply)
            latencies.append(end - due)
    return ordered, refused, latencies, replies.hexdigest()


def verify(run, cap, delay, waves, plan):
    rows = waves * CLIENTS
    lost = rows + 1
    require(all(type(run[k]) is int for k in ("cap", "delay_ms", "waves", "start_ns", "loss_busy"))
            and (run["cap"], run["delay_ms"], run["waves"]) == (cap, delay, waves)
            and run["start_ns"] > 0 and 0 <= run["loss_busy"] < MAX_ATTEMPTS
            and len(run["samples"]) == rows, "wrong retry trial")
    for key in ("masks_before", "masks_after"):
        latency.check_masks(run[key], plan)
    rss = run["rss"]
    require(type(rss["rss_kib"]) is type(rss["peak_kib"]) is int
            and 0 < rss["rss_kib"] <= rss["peak_kib"], "invalid writer RSS")
    require(run["dropped"] == run["retry"] == [lost, lost]
            and all(type(n) is int for key in ("dropped", "retry") for n in run[key]),
            "lost ACK did not resolve to the original write")
    ordered, refused, latencies, digest = attempts(run["samples"], rows)
    require(digest == run["reply_sha256"], "response hash differs")
    # The post-window mutation is the only one with no client ACK before
    # restart. Recreate it independently of the retry response.
    ordered.append((rows, None))
    trace = hashlib.sha256(struct.pack("<QQ", lost, lost))
    journal = hashlib.sha256()
    start = run["start_ns"]
    previous = start
    size = 0
    at = 0
    barriers = {0: start}
    latest = [None] * CLIENTS
    for i, event in enumerate(run["syncs"]):
        require(len(event) == 4 and all(type(n) is int and 0 <= n < 2**64 for n in event),
                "invalid retry sync trace")
        before, entered, finished, offset = event
        require(previous <= before <= entered <= finished, "unordered journal barriers")
        if i == 0:
            require(entered - before >= delay * 1_000_000, "injected delay missing")
        trace.update(EVENT.pack(*event))
        count, remainder = divmod(offset - size - 44, FRAME)
        stop = at + count
        require(remainder == 0 and 1 <= count <= cap and stop <= lost
                and (stop <= rows or at == rows), "invalid durable group or reservation overflow")
        frames = []
        for pos in range(at, stop):
            slot, ack = ordered[pos]
            if ack is not None:
                require(ack["high"] == stop and start + ack["send_ns"] <= before
                        and finished <= start + ack["end_ns"], "ACK inconsistent with journal sync")
            else:
                require(before >= start + max(s["attempts"][-1]["end_ns"] for s in run["samples"]),
                        "lost ACK probe overlapped scheduled writes")
            data = frame(slot, pos + 1)
            latest[slot % CLIENTS] = data
            frames.append(data)
        journal.update(group(at + 1, frames))
        barriers[stop] = finished
        at, size, previous = stop, offset, finished
    require(at == lost and trace.hexdigest() == run["trace_sha256"], "missing or altered retry trace")
    watermarks = list(barriers)
    times = list(barriers.values())
    for ack in refused:
        # A watermark may advance while a reply waits in the TCP stack,
        # but it cannot predate any barrier already complete before send.
        prior = watermarks[bisect_right(times, start + ack["send_ns"]) - 1]
        require(ack["high"] in barriers and prior <= ack["high"]
                and barriers[ack["high"]] <= start + ack["end_ns"],
                "Busy reported an uncommitted group")
    pointer = struct.pack("<36Q", 0x31474243, 1, 65536, 1, *([0] * 32))
    files = {"ACTIVE": hashlib.sha256(pointer + struct.pack("<Q", checksum(pointer))).hexdigest(),
             "j0000000000000001": journal.hexdigest()}
    require(run["files"] == run["restarted"] == files
            and run["live"] == hashlib.sha256(b"".join(latest)).hexdigest(),
            "persistent or reopened state differs from scheduled history")
    elapsed = max(waves * PERIOD, max(s["attempts"][-1]["end_ns"] for s in run["samples"]))
    busy = [a["end_ns"] - a["send_ns"] for a in refused]
    return dict(offered=rows, attempts=rows + len(busy), busy=len(busy), retries=len(busy),
                unique_writes=rows, commits=len(barriers) - 2, goodput=rows * 1e9 / elapsed,
                elapsed_ns=elapsed,
                offered_per_second=CLIENTS * 1e9 / PERIOD,
                scheduled=latency.describe(latencies), busy_latency=latency.describe(busy) if busy else None)
