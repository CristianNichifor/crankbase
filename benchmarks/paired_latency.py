# SPDX-License-Identifier: Apache-2.0
"""Correlate CBJ2 socket service and client latency on a Linux monotonic clock."""

from contextlib import ExitStack
from hashlib import sha256
from pathlib import Path
import socket
from tempfile import TemporaryDirectory

from journal_load import files
import latency
from resident import serve
import socket_trace
import stress
from summary import require
import sustained
from test_journal64 import group


WAVES = {"smoke": 4, "chunk": 64}
BUILDS = ("release", "probe")


def trial(root, compiler, bins, clients, waves, build):
    folder = root / "store"
    folder.mkdir()
    children = []
    trace = root / "trace"
    binary = bins["socket_trace" if build == "probe" else "journal_server"]
    rows = clients * waves
    with ExitStack() as stack:
        sink = stack.enter_context(trace.open("xb")) if build == "probe" else None
        first, _ = stack.enter_context(serve(compiler, binary, root, places=clients,
                                             stdout=sink, on_start=children.append))
        peers = stress.connections(first, stack, clients)
        flags = [peer.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY) for peer in peers]
        pid = children[0].pid
        before = latency.writer_masks(pid)
        run = stress.drive(peers, sustained.PERIOD, pid, rows=rows, drain=sustained.DRAIN,
                           sample_at=set(sustained.sample_points(rows)),
                           request=lambda i: sustained.packet(i % clients, i // clients + 1))
        after = latency.writer_masks(pid)
    run.update(clients=clients, build=build, client_nodelay=flags, masks_before=before, masks_after=after,
               files=files(folder), trace=socket_trace.parse(trace.read_bytes()) if build == "probe" else None)
    return run


def journal_digest(slots, sizes, clients):
    # Reconstruct the durable bytes in assigned sequence order. Build at
    # most one group, including its checksums and commit footer, at a time.
    digest = sha256()
    start = 0
    for size in sizes:
        records = [sustained.packet(slots[i] % clients, slots[i] // clients + 1, i + 1)
                   for i in range(start, start + size)]
        digest.update(group(start + 1, records))
        start += size
    return digest.hexdigest()


def metrics(run, clients, waves, build):
    require(run["build"] == build and run["clients"] == clients and type(run["start_ns"]) is int
            and run["start_ns"] > 0, "unexpected CBJ2 timing workload")
    flags = run["client_nodelay"]
    require(flags == [1] * clients and all(type(n) is int for n in flags), "CBJ2 socket options differ")
    rows = clients * waves
    slots, sizes = stress.verify_schedule(run, clients, sustained.PERIOD, rows,
                                          len(sustained.sample_points(rows)), sustained.DRAIN)
    require(run["files"] == {"JOURNAL": journal_digest(slots, sizes, clients)}, "CBJ2 journal differs")
    samples = run["samples"]
    elapsed = max(waves * sustained.PERIOD, max(s["end_ns"] for s in samples))
    result = dict(writes=rows, commits=len(sizes), writes_per_second=rows * 1e9 / elapsed,
                  client_e2e=latency.describe([s["end_ns"] - s["due_ns"] for s in samples]),
                  driver=latency.describe([s["send_ns"] - s["due_ns"] for s in samples]))
    if build == "release":
        require(run["trace"] is None, "release run contains a socket trace")
        return result

    points = socket_trace.validate(run["trace"], samples, clients, run["start_ns"])
    # The last sequence in each durable group contributes exactly one
    # fsync duration, even when the group acknowledged dozens of sockets.
    syncs = [p["fsync_ns"] for p, s in zip(points, samples, strict=True) if s["sequence"] == s["high"]]
    require(len(syncs) == len(sizes), "CBJ2 sync count differs")
    result.update(server_commit=latency.describe([p["server_commit_ns"] for p in points]),
                  fsync=latency.describe(syncs),
                  ack=latency.describe([s["end_ns"] - p["send_ns"]
                                        for p, s in zip(points, samples, strict=True)]),
                  send_to_read=latency.describe([p["read_ns"] - s["send_ns"]
                                                 for p, s in zip(points, samples, strict=True)]))
    return result


def collect(work, compiler, bins, profile):
    runs = []
    waves = WAVES[profile]
    for clients in sustained.CLIENTS:
        for build in BUILDS:
            with TemporaryDirectory(dir=work) as directory:
                run = trial(Path(directory), compiler, bins, clients, waves, build)
                run["metrics"] = metrics(run, clients, waves, build)
                runs.append(run)
    return dict(profile=profile, period_ns=sustained.PERIOD, waves=waves, runs=runs)


def placement(plan):
    latency.describe_placement(plan)
    client, server = plan["client"], plan["server"]
    siblings = [plan["siblings"][str(cpu)] for cpu in (client, server)]
    if client == server:
        label = "shared logical CPU"
    elif "unknown" in siblings:
        label = "physical separation unknown"
    elif siblings[0] == siblings[1]:
        label = "shared reported core"
    else:
        label = "distinct reported cores"
    return f"Driver CPU {client}, writer CPU {server} ({label}). Masks checked before and after each run."


def pair(times):
    return f"{times['p50_ns']/1e6:.3f} / {times['p99_ns']/1e6:.3f}"


def slow_request_phases(samples, points):
    """Return a nonoverlapping latency breakdown for one nearest-rank p99 request."""
    require(len(samples) == len(points) and samples, "CBJ2 probe samples and observations differ")
    order = sorted(range(len(samples)), key=lambda i: (samples[i]["end_ns"] - samples[i]["due_ns"], i))
    index = order[(len(order) * 99 - 1) // 100]
    sample, point = samples[index], points[index]
    e2e = sample["end_ns"] - sample["due_ns"]
    phases = dict(
        driver=sample["send_ns"] - sample["due_ns"],
        send_to_read=point["read_ns"] - sample["send_ns"],
        read_to_send_without_fsync=point["send_ns"] - point["read_ns"] - point["fsync_ns"],
        fsync=point["fsync_ns"],
        ack=sample["end_ns"] - point["send_ns"],
    )
    require(all(type(value) is int and value >= 0 for value in phases.values()),
            "negative or invalid CBJ2 request phase")
    require(sum(phases.values()) == e2e, "CBJ2 request phases do not sum to client latency")
    return dict(index=index, sequence=sample["sequence"], e2e=e2e, phases=phases)


def milliseconds(ns):
    return f"{ns // 1_000_000}.{ns % 1_000_000:06d}"


def render(data, profile, plan):
    waves = WAVES[profile]
    require(data["profile"] == profile and data["period_ns"] == sustained.PERIOD and data["waves"] == waves,
            "changed CBJ2 latency schedule")
    lines = ["### CBJ2 socket and scheduled latency", "", placement(plan), "",
             "| Peers | Writes per run | Release client | Probe client | Probe receive to ACK send return | Driver lag | Send to read | ACK delivery | Journal sync |",
             "| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    schedule = [(clients, build) for clients in sustained.CLIENTS for build in BUILDS]
    slow = []
    for (clients, build), run in zip(schedule, data["runs"], strict=True):
        latency.check_masks(run["masks_before"], plan)
        latency.check_masks(run["masks_after"], plan)
        stats = metrics(run, clients, waves, build)
        require(stats == run["metrics"], "CBJ2 latency summary differs from raw samples")
        if build == "release":
            control = pair(stats["client_e2e"])
        else:
            times = " | ".join(pair(stats[k]) for k in ("client_e2e", "server_commit", "driver",
                                                       "send_to_read", "ack", "fsync"))
            lines.append(f"| {clients} | {stats['writes']:,} | {control} | {times} |")
            points = socket_trace.validate(run["trace"], run["samples"], clients, run["start_ns"])
            slow.append((clients, slow_request_phases(run["samples"], points)))
    lines += ["", f"All times are p50 / p99 in ms. One driver multiplexes all sockets for {waves} waves "
              "at 10 ms intervals. Each release run precedes a separate instrumented run on a fresh store. "
              "Client latency starts at scheduled arrival and ends when the full ACK is read.",
              "", "Probe receive to ACK send return spans the first successful server receive return through the "
              "final ACK send return per request. It is an elapsed syscall envelope across two calls, not kernel "
              "CPU consumed by either syscall. Driver lag ends at the first successful client send attempt. Send to read spans that "
              "attempt through the first server receive return, including any socket backlog. ACK delivery starts "
              "at entry to the final successful server send and ends at client completion, so it overlaps the "
              "server interval. Journal sync is counted "
              "once per durable group. These are elapsed syscall-boundary observations, not kernel CPU time. "
              "Percentiles cannot be added. Tracing can change timing and grouping.",
              "", "#### One slow probe request per client count (ms)", "",
              "Each row follows the same request selected at nearest-rank p99 of scheduled-to-ACK latency. "
              "The phases are disjoint and their integer nanoseconds sum exactly to that request's end-to-end latency.",
              "", "| Peers | Sequence | Scheduled to ACK complete | Driver lag | Send to first read | "
              "Read to ACK send start, excluding fsync | Journal fsync | ACK send start to complete | Phase sum |",
              "| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for clients, record in slow:
        phases = record["phases"]
        total = sum(phases.values())
        lines.append(
            f"| {clients} | {record['sequence']} | {milliseconds(record['e2e'])} | "
            f"{milliseconds(phases['driver'])} | {milliseconds(phases['send_to_read'])} | "
            f"{milliseconds(phases['read_to_send_without_fsync'])} | {milliseconds(phases['fsync'])} | "
            f"{milliseconds(phases['ack'])} | {milliseconds(total)} |"
        )
    return "\n".join(lines)
