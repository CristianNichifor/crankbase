# SPDX-License-Identifier: Apache-2.0
"""Replay Linux generation I/O traces against the verified second window."""

from bisect import bisect_right
from hashlib import sha256
from operator import itemgetter
import struct

import export_pressure
from summary import require

HEADER = struct.Struct("<4sIQQ")
EVENT = struct.Struct("<QQQQIHH")
WRITE, APPEND, FILE, DIRECTORY = range(4)


def parse(raw):
    require(len(raw) >= HEADER.size, "short generation trace")
    magic, count, start, end = HEADER.unpack_from(raw)
    require(magic == b"CGI1" and 0 < count <= 262144 and len(raw) == HEADER.size + count * EVENT.size,
            "invalid generation trace framing")
    return dict(start_ns=start, end_ns=end, sha256=sha256(raw).hexdigest(),
                events=[list(row) for row in EVENT.iter_unpack(raw[HEADER.size:])])


def validate(trace):
    start, end, rows = trace["start_ns"], trace["end_ns"], trace["events"]
    require(type(start) is int and type(end) is int and 0 < start < end < 2**64
            and 0 < len(rows) <= 262144, "invalid generation lifetime")
    digest = sha256(HEADER.pack(b"CGI1", len(rows), start, end))
    last = start
    for row in rows:
        require(len(row) == 7 and all(type(n) is int for n in row), "invalid generation event")
        a, b, total, longest, size, count, kind = row
        require(last <= a <= b <= end and 1 <= count <= 256 and kind in (WRITE, APPEND, FILE, DIRECTORY)
                and 0 <= size < 2**32 and (size >= count if kind == WRITE else size == 0)
                and 0 <= longest <= total <= min(b-a, count * longest), "invalid generation I/O")
        if count == 1:
            require(total == b-a, "inconsistent generation duration")
        else:
            require(kind == WRITE and longest < 100000 and b-a <= 2000000, "invalid write coalescing")
        last = b
        digest.update(EVENT.pack(*row))
    require(digest.hexdigest() == trace["sha256"], "generation trace digest mismatch")
    return rows


def split_writer(events, run):
    start = run["start_ns"]
    require([e[-1] for e in events[:2]] == [APPEND, DIRECTORY] and events[1][1] <= start,
            "missing empty successor startup")
    ordered = sorted(run["samples"], key=itemgetter("sequence"))
    span = len(ordered)
    require(2 <= span <= 65536, "invalid generation size")
    at, pos = 0, 2
    while at < span:
        stop = ordered[at]["high"] - span
        require(at < stop <= min(span, at + 64), "invalid generation batch size")
        group = ordered[at:stop]
        require(all(s["sequence"] == span + i + 1 and s["high"] == span + stop
                    for i, s in enumerate(group, at)), "inconsistent generation ACKs")
        first = pos
        size = 0
        while pos < len(events) and events[pos][-1] == WRITE:
            size += events[pos][4]
            pos += 1
        require(size == len(group) * 12020 + 44 and pos < len(events) and events[pos][-1] == APPEND,
                "generation group bytes or sync mismatch")
        require(events[first][0] >= start + max(s["send_ns"] for s in group)
                and events[pos][1] <= start + min(s["end_ns"] for s in group),
                "generation sync outside client interval")
        at, pos = stop, pos + 1
    switch = events[pos:]
    require([e[-1] for e in switch if e[-1] != WRITE] == [APPEND, DIRECTORY, FILE, DIRECTORY, DIRECTORY]
            and all(e[-1] == WRITE for e in switch[2:-3]) and sum(e[4] for e in switch) == 296,
            "missing generation switch")
    require(switch[-1][1] <= start + min(s["end_ns"] for s in group),
            "generation ACK before switch completed")
    return events[2:pos], switch


def verify_export(rows, span, interval_bytes=0):
    # Reconstruct the three published file lengths, allowing short writes.
    pending = 0
    barriers = []
    for row in rows:
        pending += row[4]
        if row[-1] != WRITE:
            barriers.append((row[-1], pending))
            pending = 0
    require(type(interval_bytes) is int and interval_bytes in (0, 1 << 20, 2 << 20, 4 << 20, 8 << 20),
            "unknown generation sync interval")
    # Sync offsets count padded payload bytes. The first interval also
    # writes the 80-byte header. Exactly one final sync covers the tail.
    payload = ((span + 255) // 256) * 3072000
    directory = (DIRECTORY, 0)
    expected = [directory]
    last = -80
    if interval_bytes:
        for offset in range(interval_bytes, payload, interval_bytes):
            expected.append((FILE, offset - last))
            last = offset
    expected += [(FILE, payload - last), (FILE, 6068), directory, directory, (FILE, 64)]
    require(not pending and barriers == expected + [directory] * 4,
            "generation export bytes or barriers mismatch")


def overlap(rows, start, end):
    """Bound time inside calls, excluding space between aggregated short writes."""
    low = high = 0
    pos = bisect_right(rows, start, key=itemgetter(1))
    while pos < len(rows) and rows[pos][0] < end:
        a, b, total = rows[pos][:3]
        clipped = min(b, end) - max(a, start)
        low += max(0, total - (b-a-clipped))
        high += min(total, clipped)
        pos += 1
    return [low, high]


def stats(rows):
    return dict(calls=sum(r[5] for r in rows), bytes=sum(r[4] for r in rows),
                total_ns=sum(r[2] for r in rows), max_ns=max(r[3] for r in rows))


def analyze(writer_trace, exporter_trace, run, *, interval_bytes=0):
    wal, switch = split_writer(validate(writer_trace), run)
    export = validate(exporter_trace)
    verify_export(export, len(run["samples"]), interval_bytes)
    start = run["start_ns"]
    replies = sorted(start + s["end_ns"] for s in run["samples"])
    a, b = exporter_trace["start_ns"], exporter_trace["end_ns"]
    require(writer_trace["start_ns"] <= a < b <= writer_trace["end_ns"]
            and replies[-1] <= writer_trace["end_ns"], "trace outside writer lifetime")
    groups = {}
    for name, rows in (("journal", wal), ("switch", switch), ("export", export)):
        groups[name + "_write"] = [r for r in rows if r[-1] == WRITE]
        groups[name + "_fsync"] = [r for r in rows if r[-1] != WRITE]
    gaps = sorted(((right-left, left, right) for left, right in zip(replies, replies[1:])), reverse=True)
    evidence = []
    for duration, left, right in gaps:
        if evidence and duration <= 100_000_000:
            break
        evidence.append(dict(start_ns=left, gap_ns=duration,
                             overlap_ns={k: overlap(rows, left, right) for k, rows in groups.items()}))
    pressure = export_pressure.pressure(run, [e for e in export if e[-1] == FILE])
    return dict(pressure=pressure, coverage=export_pressure.coverage(run, exporter_trace, pressure["barriers"]),
                export_ns=b-a, replies_during_export=sum(a <= t < b for t in replies),
                gaps_over_100ms=sum(d > 100_000_000 for d, _, _ in gaps), gaps=evidence,
                calls={k: stats(rows) for k, rows in groups.items()})


def render(metrics, label="Export"):
    gap = metrics["gaps"][0]
    lines = [f"**{label}** observed {metrics['replies_during_export']:,} replies during "
             f"{metrics['export_ns']/1e9:.3f} s of exporter lifetime. "
             f"{metrics['gaps_over_100ms']} inter-reply gaps exceeded 100 ms. "
             f"The longest gap was {gap['gap_ns']/1e6:.3f} ms.", "",
             "| Successful call | Count | Total ms | Max ms | Inside longest gap ms |",
             "| --- | ---: | ---: | ---: | ---: |"]
    for key, values in metrics["calls"].items():
        lo, hi = gap["overlap_ns"][key]
        bound = f"{lo/1e6:.3f}" if lo == hi else f"{lo/1e6:.3f}–{hi/1e6:.3f}"
        lines.append(f"| {key.replace('_', ' ')} | {values['calls']:,} | {values['total_ns']/1e6:.3f} "
                     f"| {values['max_ns']/1e6:.3f} | {bound} |")
    lines.extend(export_pressure.render_coverage(metrics["coverage"]))
    lines.extend(export_pressure.render(metrics["pressure"]))
    lines += ["", "Times include scheduling inside calls. Ranges bound coalesced short writes. "
              "Concurrent calls can overlap and timing alone cannot establish cause."]
    return "\n".join(lines)
