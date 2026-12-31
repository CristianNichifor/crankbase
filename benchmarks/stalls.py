# SPDX-License-Identifier: Apache-2.0
"""Correlate client reply gaps with the writer's Linux clock and syscall trace."""

from bisect import bisect_left
from itertools import pairwise
from statistics import median_low

from latency import check_masks
from summary import require
import sustained


THRESHOLD = 100_000_000


def backlog(samples):
    # All times are relative to the first offered wave. Before each reply,
    # separate work due from work already handed to the local TCP stack.
    due = sorted(s["due_ns"] for s in samples)
    sent = sorted(s["submitted_ns"] for s in samples)
    ends = sorted(s["end_ns"] for s in samples)
    gaps = []
    for i, (left, right) in enumerate(pairwise(ends), 1):
        if right - left > THRESHOLD:
            pending = bisect_left(due, right) - i
            submitted = bisect_left(sent, right) - i
            gaps.append(dict(start_ns=left, end_ns=right, gap_ns=right-left,
                             due_pending=pending, submitted_pending=submitted))
    return dict(gaps=gaps, max_gap_ns=max(b-a for a, b in pairwise(ends)),
                driver_p50_ns=median_low(s["send_ns"] - s["due_ns"] for s in samples),
                submitted_p50_ns=median_low(s["end_ns"] - s["submitted_ns"] for s in samples),
                submitted_peak=max(bisect_left(sent, t) - i for i, t in enumerate(ends)),
                pending_at_last_wave=len(due) - bisect_left(ends, due[-1]),
                drain_ns=ends[-1] - due[-1])


def correlate(run, trace):
    import stall_trace
    start = run["start_ns"]
    samples = run["samples"]
    stall_trace.validate(trace, commits=run["metrics"]["commits"])
    events = trace["events"]
    ends = [s["end_ns"] for s in samples]
    require(type(start) is int and start > 0 and events[0][0] < start + min(ends)
            and events[-1][1] >= start + max(ends), "trace does not cover client responses")
    result = backlog(samples)
    counters = stall_trace.summary(trace, start, start + max(ends))
    # Keep every gap in the JSON file. Display the longest five.
    for gap in result["gaps"]:
        gap["counters"] = stall_trace.summary(trace, start + gap["start_ns"], start + gap["end_ns"])
    return dict(counters=counters, **result)


def collect(work, compiler, bins, profile):
    import stall_trace
    path = work / "trace"
    with path.open("xb") as sink:
        run = sustained.trial(work, compiler, dict(bins, updates=bins["stall"]), 64,
                              sustained.waves(profile, 64), stdout=sink)
    trace = stall_trace.parse(path.read_bytes())
    return dict(run=run, trace=trace, analysis=correlate(run, trace))


def switches(value):
    return "—" if value is None else f"{value:,}"


def render(data, control, profile, plan):
    run = data["run"]
    check_masks(run["cpu_masks"], plan)
    require(run["metrics"] == sustained.metrics(run, 64, sustained.waves(profile, 64)),
            "stall workload differs from raw responses")
    probe = correlate(run, data["trace"])
    require(probe == data["analysis"], "stall analysis differs from raw events")
    lines = ["### Sustained write stalls at 64 peers", "",
             "| Run | Writes/s | p50 ms | Driver p50 ms | Submitted to reply p50 ms | Gaps >100 ms | Max gap ms | Due peak | Submitted peak | Final wave pending |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for name, trial, stats in (("Release", control, backlog(control["samples"])), ("Probe", run, probe)):
        m = trial["metrics"]
        lines.append(f"| {name} | {m['replies_per_second']:.0f} | {m['latency']['p50_ns']/1e6:.3f} | "
                     f"{stats['driver_p50_ns']/1e6:.3f} | {stats['submitted_p50_ns']/1e6:.3f} | "
                     f"{len(stats['gaps'])} | {stats['max_gap_ns']/1e6:.3f} | {m['max_due_pending']:,} | "
                     f"{stats['submitted_peak']:,} | {stats['pending_at_last_wave']:,} |")
    c = probe["counters"]
    lines += ["", "Driver time ends at the first successful send attempt. Submitted means the final byte "
              "entered the local TCP stack. Pending counts include all replies still unseen by the client. "
              "Final wave includes its 64 arrivals. A reply gap measures time between consecutive completions.",
              "", "| Probe interval | Max fsync ms | Total fsync overlap ms | Max epoll wait ms | Max wake gap ms | Switch span ms | Voluntary switches | Involuntary switches |",
              "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    intervals = [("Full load", c)]
    for gap in sorted(probe["gaps"], key=lambda g: -g["gap_ns"])[:5]:
        intervals.append((f"{gap['gap_ns']/1e6:.1f} ms gap at {gap['start_ns']/1e9:.3f} s", gap["counters"]))
    for label, item in intervals:
        lines.append(f"| {label} | {item['max_fsync_ns']/1e6:.3f} | {item['fsync_overlap_ns']/1e6:.3f} | {item['max_epoll_wait_ns']/1e6:.3f} | "
                     f"{item['epoll_wait_gap_ns']/1e6:.3f} | {item['switch_span_ns']/1e6:.3f} | {switches(item['ru_nvcsw'])} | "
                     f"{switches(item['ru_nivcsw'])} |")
    lines += ["", f"Longest WAL, manifest and directory fsyncs were {c['max_wal_fsync_ns']/1e6:.3f}, "
              f"{c['max_manifest_fsync_ns']/1e6:.3f} and {c['max_directory_fsync_ns']/1e6:.3f} ms. "
              "The diagnostic run is separate from release. The wrapper's trace buffer is outside the Crank heap.",
              "", "Up to five longest gaps shown. Syscall maxima include overlapping calls in full. Wake gaps "
              "include work between successful epoll returns. Switches cover observed samples in each interval. "
              "A dash means insufficient samples. These counters cannot identify hypervisor preemption or storage throttling."]
    return "\n".join(lines)
