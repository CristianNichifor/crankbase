# SPDX-License-Identifier: Apache-2.0
"""Measure Linux idle sockets separately from bounded CBU1 request storage."""

from contextlib import contextmanager, ExitStack
from hashlib import sha256
from pathlib import Path
import resource
import socket
from tempfile import TemporaryDirectory
from time import perf_counter_ns

from latency import describe
from resident import serve
from stress import memory, REPLY
from summary import require
from sustained import packet
from test_row_server import receive
from test_updates import manifest


SLOTS = 64
COUNTS = {"smoke": (256,), "chunk": (256, 1024, 4096)}


@contextmanager
def descriptors(count):
    # The driver and writer each need a descriptor per peer. Raise the
    # driver's soft limit before the fork and restore it after the trial.
    prior, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    needed = count + 64
    change = prior != resource.RLIM_INFINITY and prior < needed
    if change:
        require(hard == resource.RLIM_INFINITY or hard >= needed,
                f"admission requires a descriptor limit of at least {needed}")
        resource.setrlimit(resource.RLIMIT_NOFILE, (needed, hard))
    try:
        yield
    finally:
        if change:
            resource.setrlimit(resource.RLIMIT_NOFILE, (prior, hard))


def state(folder):
    return {name: sha256((folder / name).read_bytes()).hexdigest()
            for name in ("VERSIONS.MANIFEST", "VERSIONS.WAL")}


def probe_all(peers, request, version):
    digest = sha256()
    for peer in peers:
        peer.sendall(request)
        ack = receive(peer)
        require(ack == (version, version), "peer could not acknowledge the expected version")
        digest.update(REPLY.pack(*ack))
    return digest.hexdigest()


def trial(work, compiler, binary, count):
    folder = work / "store"
    folder.mkdir()
    trace = work / "options"
    children = []
    first = packet(0, 1)
    second = packet(0, 2)
    with trace.open("xb") as sink, serve(compiler, binary, work, places=count, tune_listener=True,
                                        stderr=sink, on_start=children.append) as (origin, _), ExitStack() as stack:
        pid = children[0].pid
        peers = [origin]
        probes = []
        snapshots = []
        for n in (1, 64, 128, count):
            while len(peers) < n:
                peer = stack.enter_context(socket.create_connection(origin.getpeername(), timeout=10))
                peer.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                peers.append(peer)
            # Every sample follows a complete sweep of all currently open
            # sockets. The final sweep includes even the earliest connections.
            probes.append(probe_all(peers, first, 1))
            snapshots.append(dict(peers=n, **memory(pid)))

        for peer in peers[:SLOTS]:
            peer.sendall(first[:64])
        # Wait for the partial frames to occupy the pool. Retrying the first
        # row is safe even if this probe races a readiness turn.
        for _ in range(100):
            peers[-1].sendall(first)
            ack = receive(peers[-1])
            if ack == (0, 0):
                break
            require(ack == (1, 1), "invalid saturation probe")
        else:
            raise ValueError("request pool never saturated")
        waits = []
        for peer in peers[SLOTS:]:
            start = perf_counter_ns()
            peer.sendall(second)
            require(receive(peer) == (0, 0), "saturated request changed state")
            waits.append(perf_counter_ns() - start)
        busy = state(folder)
        pressure = memory(pid)
        for peer in peers[:SLOTS]:
            peer.sendall(first[64:])
        for peer in peers[:SLOTS]:
            require(receive(peer) == (1, 1), "partial frame was lost")
        # Retry from a previously refused peer first, then verify every
        # original socket including all 64 that had held a partial frame.
        probes.append(probe_all(reversed(peers), second, 2))
        drained = memory(pid)
    return dict(peers=count, options=trace.read_text(encoding="ascii"), probe_sha256=probes,
                idle=snapshots, pressure=pressure, drained=drained, busy_ns=waits,
                before=busy, after=state(folder))


def collect(work, compiler, bins, profile):
    runs = []
    for count in COUNTS[profile]:
        with descriptors(count), TemporaryDirectory(dir=work) as directory:
            runs.append(trial(Path(directory), compiler, bins["policy"], count))
    return dict(profile=profile, runs=runs)


def check(run, count):
    require(type(run["peers"]) is int and run["peers"] == count and run["options"] == "+" * count
            and len(run["busy_ns"]) == count - SLOTS, "missing accepted socket or Busy result")
    log = b""
    for version, key in enumerate(("before", "after"), 1):
        log += packet(0, version, version)
        require(run[key] == {"VERSIONS.WAL": sha256(log).hexdigest(),
                             "VERSIONS.MANIFEST": sha256(manifest(log, version)).hexdigest()},
                "admission changed durable state")
    probes = []
    for entry, n in zip(run["idle"], (1, 64, 128, count), strict=True):
        require(type(entry["peers"]) is int and entry["peers"] == n, "unexpected peer count")
        probes.append(sha256(REPLY.pack(1, 1) * n).hexdigest())
    probes.append(sha256(REPLY.pack(2, 2) * count).hexdigest())
    require(probes == run["probe_sha256"], "missing or altered peer sweep")
    for entry in [*run["idle"], run["pressure"], run["drained"]]:
        rss, peak = entry["rss_kib"], entry["peak_kib"]
        require(type(rss) is int and type(peak) is int and 0 < rss <= peak, "invalid admission RSS")
    return describe(run["busy_ns"])


def render(data, profile):
    require(profile in COUNTS and data["profile"] == profile, "unexpected admission profile")
    lines = ["### Hybrid request admission", "",
             "| Open peers | Idle RSS KiB | Full pool RSS KiB | Peak KiB | <6 MiB | <8 MiB | Busy replies | Busy p50 / p99 µs |",
             "| ---: | ---: | ---: | ---: | --- | --- | ---: | ---: |"]
    for run, count in zip(data["runs"], COUNTS[profile], strict=True):
        times = check(run, count)
        peak = max(row["peak_kib"] for row in [*run["idle"], run["pressure"], run["drained"]])
        lines.append(f"| {count:,} | {run['idle'][-1]['rss_kib']:,} | {run['pressure']['rss_kib']:,} | "
                     f"{peak:,} | {'Met' if peak < 6144 else 'Missed'} | {'Met' if peak < 8192 else 'Missed'} | "
                     f"{len(run['busy_ns']):,} | {times['p50_ns']/1000:.1f} / {times['p99_ns']/1000:.1f} |")
    lines += ["", "Each row uses a fresh writer. Every socket acknowledged a request before and after saturation. "
              "A Linux link wrapper checked TCP_NODELAY and SO_KEEPALIVE on every accept. "
              "While 64 partial requests held the input pool, all other peers received Busy. "
              "Retrying after drain produced exactly one new durable version.",
              "", "Peak is the server process high water through the final sweep. It excludes kernel socket buffers "
              "and driver memory. Sequential refusal latency includes transfer of the full 12,020-byte frame. "
              "This does not measure simultaneous write capacity or transaction pooling."]
    return "\n".join(lines)
