# SPDX-License-Identifier: Apache-2.0
"""Correlate verified exporter barriers with the independent TCP schedule."""

from bisect import bisect_left, bisect_right

from summary import require


def pressure(run, files):
    # The export verifier has checked publication order and write lengths.
    # Intermediate barriers, if any, precede the three final file barriers.
    require(len(files) >= 3, "missing exporter file barriers")
    start = run["start_ns"]
    samples = run["samples"]
    for s in samples:
        times = tuple(s[key] for key in ("due_ns", "send_ns", "submitted_ns", "end_ns"))
        require(all(type(v) is int for v in times) and times[0] >= 0 and times == tuple(sorted(times)),
                "invalid client submission order")

    def absolute(field):
        return sorted(start + s[field] for s in samples)

    due, sent, replies = map(absolute, ("due_ns", "submitted_ns", "end_ns"))

    def at(t):
        # Left limits give consistent half-open intervals even on tied clocks.
        done = bisect_left(replies, t)
        return dict(due=bisect_left(due, t) - done, submitted=bisect_left(sent, t) - done,
                    replies=done)

    def peak(arrivals):
        # Outstanding work increases only on arrival. Include the whole wave
        # and remove all simultaneous completions before measuring its size.
        return max(i + 1 - bisect_right(replies, t) for i, t in enumerate(arrivals))

    names = ["periodic"] * (len(files) - 3) + ["segment", "index", "manifest"]
    intervals = []
    for name, row in zip(names, files, strict=True):
        a, b = row[:2]
        before, after = at(a), at(b)
        intervals.append(dict(file=name, start_ns=a, elapsed_ns=b-a, before=before, after=after,
                              progress=after["replies"]-before["replies"]))
    return dict(peak_due=peak(due), peak_submitted=peak(sent),
                drain_ns=replies[-1]-due[-1], barriers=intervals)


def render(result):
    rows = result["barriers"]
    lines = ["", f"Peak outstanding from scheduled arrival **{result['peak_due']:,}**. "
             f"Peak after full socket submission **{result['peak_submitted']:,}**. "
             f"Last scheduled wave to final reply **{result['drain_ns']/1e6:,.3f} ms**.", "",
             "| Export file sync | ms | Due pending before → after | Submitted pending before → after | Replies during sync |",
             "| --- | ---: | ---: | ---: | ---: |"]
    if len(rows) > 3:
        periodic = rows[:-3]
        worst = max(periodic, key=lambda row: row["elapsed_ns"])
        rows = [dict(worst, file=f"longest of {len(periodic)} periodic"), *rows[-3:]]
    for row in rows:
        a, b = row["before"], row["after"]
        lines.append(f"| {row['file']} | {row['elapsed_ns']/1e6:,.3f} | {a['due']:,} → {b['due']:,} | "
                     f"{a['submitted']:,} → {b['submitted']:,} | {row['progress']:,} |")
    lines += ["", "Scheduled work includes driver delay. Submitted work can still be in TCP buffers. "
              "Both counts end at the client reply and neither measures the server queue directly."]
    return lines
