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


def coverage(run, trace, barriers):
    """Distinguish time with scheduled arrivals from the final reply drain."""
    start = run["start_ns"]
    last_due = start + max(s["due_ns"] for s in run["samples"])
    last_reply = start + max(s["end_ns"] for s in run["samples"])
    begin, end = trace["start_ns"], trace["end_ns"]
    require(start <= last_due <= last_reply and begin < end, "invalid export coverage timeline")
    active = max(0, min(end, last_due) - max(begin, start))
    # Count file syncs wholly inside the arrival window. A sync that straddles
    # either boundary gets no credit, even when its overlap is substantial.
    covered = sum(start <= row["start_ns"] and row["start_ns"] + row["elapsed_ns"] <= last_due
                  for row in barriers)
    phases = {}
    for row in barriers[-3:]:
        a, b = row["start_ns"], row["start_ns"] + row["elapsed_ns"]
        if a < start:
            label = "Before first wave" if b <= start else "Crossed first wave"
        elif b <= last_due:
            label = "During arrivals"
        elif a < last_due:
            label = "Crossed last wave"
        elif a >= last_reply:
            label = "After last reply"
        else:
            label = "During drain" if b <= last_reply else "Crossed last reply"
        phases[row["file"]] = label
    return dict(arrivals_ns=active, export_ns=end-begin, covered=covered, total=len(barriers),
                phases=phases, after_last_reply_ns=max(0, end-max(begin, last_reply)))


def render_coverage(value):
    ratio = 100 * value["arrivals_ns"] / value["export_ns"]
    lines = ["", f"Scheduled arrivals overlapped {ratio:.2f}% of exporter lifetime. "
             f"{value['covered']} of {value['total']} file syncs ran entirely between the first and last waves. "
             f"Exporter time after the last reply was {value['after_last_reply_ns']/1e6:,.3f} ms.", "",
             "| Segment sync | Index sync | Manifest sync |", "| --- | --- | --- |",
             "| " + " | ".join(value["phases"][key] for key in ("segment", "index", "manifest")) + " |"]
    if value["covered"] < value["total"]:
        lines += ["", "**Partial coverage.** The client percentiles cannot qualify all file syncs under ongoing arrivals."]
    return lines
