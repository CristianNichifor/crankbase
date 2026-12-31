# SPDX-License-Identifier: Apache-2.0
"""Replay Linux monotonic syscall timings from the single-threaded CVM1 writer."""

from bisect import bisect_left, bisect_right
from errno import EINTR
from hashlib import sha256
from operator import itemgetter
from struct import Struct


HEADER = Struct("<4sI")
EVENT = Struct("<QQIIIIIi")
CAPACITY = 524288
WAIT, WAL, MANIFEST, DIRECTORY = range(4)
STARTUP = (DIRECTORY, WAL, DIRECTORY, MANIFEST, DIRECTORY, DIRECTORY)
GROUP = (WAL, MANIFEST, DIRECTORY, DIRECTORY)


def parse(raw):
    if len(raw) < HEADER.size:
        raise ValueError("missing syscall trace")
    magic, count = HEADER.unpack_from(raw)
    if magic != b"CST1" or not 0 < count <= CAPACITY or len(raw) != HEADER.size + count * EVENT.size:
        raise ValueError("invalid syscall trace framing")
    return dict(events=[list(row) for row in EVENT.iter_unpack(memoryview(raw)[HEADER.size:])],
                sha256=sha256(raw).hexdigest())


def validate(trace, commits):
    """Check all calls, including setup and shutdown, once before interval queries."""
    events = trace["events"]
    if (type(commits) is not int or not 0 < commits <= 65536
            or not isinstance(events, list) or not 0 < len(events) <= CAPACITY):
        raise ValueError("unexpected syscall or commit count")
    digest = sha256(HEADER.pack(b"CST1", len(events)))
    previous = nv = niv = 0
    syncs = []
    for row in events:
        if not isinstance(row, list) or len(row) != 8 or any(type(n) is not int for n in row):
            raise ValueError("invalid syscall event")
        begin, end, before_v, before_i, after_v, after_i, kind, result = row
        if not (0 < begin <= end < 2**64 and begin >= previous
                and nv <= before_v <= after_v < 2**32 and niv <= before_i <= after_i < 2**32):
            raise ValueError("nonmonotonic trace or context switch counters")
        previous, nv, niv = end, after_v, after_i
        if kind not in (WAIT, WAL, MANIFEST, DIRECTORY) or not (
                result == -EINTR or 0 <= result <= (64 if kind == WAIT else 0)):
            raise ValueError("invalid syscall kind or result")
        if kind != WAIT and result == 0:
            syncs.append(kind)
        digest.update(EVENT.pack(*row))
    if tuple(syncs) != STARTUP + GROUP * commits or not any(row[6] == WAIT and row[7] > 0 for row in events):
        raise ValueError("sync sequence or epoll activity disagrees with durable groups")
    if digest.hexdigest() != trace["sha256"]:
        raise ValueError("syscall trace digest mismatch")


def summary(trace, start_ns, end_ns):
    """Query a validated trace. Both boundaries are absolute CLOCK_MONOTONIC times."""
    if type(start_ns) is not int or type(end_ns) is not int or not 0 < start_ns < end_ns:
        raise ValueError("invalid trace interval")
    events = trace["events"]
    # Ordered, non-overlapping calls allow range queries even for many gaps.
    left = bisect_left(events, start_ns, key=itemgetter(1))
    right = bisect_right(events, end_ns, key=itemgetter(0))
    counts = [0] * 4
    maxima = [0] * 4
    overlap = [0] * 4
    last_return = first = last = None
    gap = 0
    for i in range(left, right):
        begin, end, before_v, before_i, after_v, after_i, kind, result = events[i]
        # Never assign context switches from outside an ACK gap to its interior.
        if begin >= start_ns:
            last = (begin, before_v, before_i)
            first = first or last
        if end <= end_ns:
            last = (end, after_v, after_i)
            first = first or last
            if kind == WAIT and result >= 0:
                if last_return is not None:
                    gap = max(gap, end - last_return)
                last_return = end
        covered = min(end_ns, end) - max(start_ns, begin)
        if covered > 0:
            counts[kind] += 1
            maxima[kind] = max(maxima[kind], end - begin)
            overlap[kind] += covered
    # A single long call may straddle both boundaries, leaving no counters
    # sampled inside the interval. Report missing data instead of zero.
    span = last[0] - first[0] if first else 0
    return dict(max_fsync_ns=max(maxima[1:]), max_wal_fsync_ns=maxima[WAL],
                max_manifest_fsync_ns=maxima[MANIFEST], max_directory_fsync_ns=maxima[DIRECTORY],
                epoll_wait_gap_ns=gap, max_epoll_wait_ns=maxima[WAIT],
                fsync_overlap_ns=sum(overlap[1:]), epoll_overlap_ns=overlap[WAIT],
                ru_nvcsw=last[1] - first[1] if span else None,
                ru_nivcsw=last[2] - first[2] if span else None, switch_span_ns=span,
                fsync_calls=sum(counts[1:]), epoll_calls=counts[WAIT], wal_fsync_calls=counts[WAL],
                manifest_fsync_calls=counts[MANIFEST], directory_fsync_calls=counts[DIRECTORY])
