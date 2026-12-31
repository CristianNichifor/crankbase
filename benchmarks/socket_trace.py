# SPDX-License-Identifier: Apache-2.0
"""Replay Linux CLOCK_MONOTONIC observations of CBJ2 requests, syncs and replies."""

from hashlib import sha256
from struct import Struct


HEADER = Struct("<4sII")
EVENT = Struct("<10Q")
SYNC = Struct("<2Q")
CAPACITY = 4096


def encode(events, syncs):
    if not 0 < len(syncs) <= len(events) <= CAPACITY:
        raise ValueError("invalid socket trace counts")
    raw = bytearray(HEADER.pack(b"CST2", len(events), len(syncs)))
    for rows, layout in ((events, EVENT), (syncs, SYNC)):
        for row in rows:
            if (not isinstance(row, list) or len(row) != layout.size // 8
                    or any(type(n) is not int or not 0 <= n < 2**64 for n in row)):
                raise ValueError("invalid socket trace record")
            raw.extend(layout.pack(*row))
    return bytes(raw)


def parse(raw):
    if len(raw) < HEADER.size:
        raise ValueError("missing socket trace")
    magic, count, commits = HEADER.unpack_from(raw)
    offset = HEADER.size + count * EVENT.size
    if (magic != b"CST2" or not 0 < commits <= count <= CAPACITY
            or len(raw) != offset + commits * SYNC.size):
        raise ValueError("bad socket trace framing")
    buf = memoryview(raw)
    return dict(events=[list(row) for row in EVENT.iter_unpack(buf[HEADER.size:offset])],
                syncs=[list(row) for row in SYNC.iter_unpack(buf[offset:])],
                sha256=sha256(raw).hexdigest())


def validate(trace, samples, clients, start_ns):
    """Match fixed-key scheduled requests to their ACKs in actual server send order."""
    events, syncs = trace["events"], trace["syncs"]
    if (type(start_ns) is not int or start_ns <= 0 or type(clients) is not int or not 1 <= clients <= 64
            or not isinstance(events, list) or not isinstance(syncs, list)
            or len(events) != len(samples) or len(samples) % clients):
        raise ValueError("socket trace workload mismatch")
    if sha256(encode(events, syncs)).hexdigest() != trace["sha256"]:
        raise ValueError("socket trace digest mismatch")

    # The unrotated writer syncs once per new group. A short send can delay
    # a final fragment into a later turn, so use sequence order for syncs.
    by_sequence = [None] * len(events)
    previous = start_ns
    last_reply = [start_ns] * clients
    for event in events:
        key, version, seq, high, read, full, send, reply, reads, sends = event
        if not (key < clients and 1 <= version <= len(events) // clients
                and 1 <= seq <= high <= len(events) and by_sequence[seq - 1] is None):
            raise ValueError("unexpected socket frame identity")
        slot = (version - 1) * clients + key
        sample = samples[slot]
        if (sample["sequence"], sample["high"]) != (seq, high):
            raise ValueError("server and client replies differ")
        # A client on another core can receive the final bytes before send
        # returns. Likewise recv may finish before the client's send returns.
        if not (start_ns + sample["send_ns"] <= read <= full <= send <= start_ns + sample["end_ns"]
                and last_reply[key] <= read and previous <= send <= reply
                and 1 <= reads <= 12020 and 1 <= sends <= 16 and (reads > 1 or read == full)):
            raise ValueError("invalid socket timing or fragment count")
        last_reply[key] = previous = reply
        by_sequence[seq - 1] = event

    points = [None] * len(events)
    index, previous = 0, start_ns
    for begin, end in syncs:
        if index >= len(events) or not previous <= begin < end:
            raise ValueError("unexpected journal sync")
        high = by_sequence[index][3]
        if high - index > clients:
            raise ValueError("oversized journal group")
        for key, version, seq, watermark, read, full, send, reply, _, _ in by_sequence[index:high]:
            if watermark != high or not previous <= full <= begin < end <= send:
                raise ValueError("journal sync outside durable group")
            points[(version - 1) * clients + key] = dict(
                read_ns=read-start_ns, full_read_ns=full-start_ns, send_ns=send-start_ns,
                reply_ns=reply-start_ns, server_commit_ns=reply-read, fsync_ns=end-begin)
        previous, index = end, high
    if index != len(events) or None in points:
        raise ValueError("missing journal sync or response")
    return points
