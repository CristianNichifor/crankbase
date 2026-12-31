# SPDX-License-Identifier: Apache-2.0
"""Measure Linux idle sockets separately from bounded CBU1 request storage."""

from contextlib import ExitStack
from hashlib import sha256
import socket
from time import perf_counter_ns

from latency import describe
from resident import serve
from stress import memory
from summary import require
from sustained import packet
from test_row_server import receive
from test_updates import manifest


PEERS = 256
SLOTS = 64
COUNTS = (1, 64, 128, PEERS)


def state(folder):
    return {name: sha256((folder / name).read_bytes()).hexdigest()
            for name in ("VERSIONS.MANIFEST", "VERSIONS.WAL")}


def collect(work, compiler, bins):
    folder = work / "store"
    folder.mkdir()
    trace = work / "options"
    children = []
    first = packet(0, 1)
    second = packet(0, 2)
    snapshots = []
    with trace.open("xb") as sink, serve(compiler, bins["policy"], work, places=PEERS, tune_listener=True,
                                        stderr=sink, on_start=children.append) as (origin, _), ExitStack() as stack:
        peers = [origin]
        pid = children[0].pid
        for n in COUNTS:
            while len(peers) < n:
                peer = stack.enter_context(socket.create_connection(origin.getpeername(), timeout=10))
                peer.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                peers.append(peer)
            # One durable insert, then exact retries on every new peer. Receiving
            # every reply ensures the server actually accepted all connections.
            for peer in peers[snapshots[-1]["peers"] if snapshots else 0:]:
                peer.sendall(first)
                require(receive(peer) == (1, 1), "peer could not retry the first write")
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
        for peer in peers[SLOTS:]:
            peer.sendall(second)
            require(receive(peer) == (2, 2), "rejected update could not be retried")
    return dict(options=trace.read_text(encoding="ascii"), idle=snapshots, pressure=pressure,
                busy_ns=waits, before=busy, after=state(folder))


def render(data):
    require(data["options"] == "+" * PEERS and len(data["busy_ns"]) == PEERS - SLOTS,
            "missing accepted socket or Busy result")
    log = b""
    for version, key in enumerate(("before", "after"), 1):
        log += packet(0, version, version)
        require(data[key] == {"VERSIONS.WAL": sha256(log).hexdigest(),
                              "VERSIONS.MANIFEST": sha256(manifest(log, version)).hexdigest()},
                "admission changed durable state")
    times = describe(data["busy_ns"])
    lines = ["### Hybrid request admission", "",
             "| State | Peers | RSS KiB | Process high water KiB |",
             "| --- | ---: | ---: | ---: |"]
    require(set(data["pressure"]) == {"rss_kib", "peak_kib"}, "invalid pressure sample")
    for entry, count in zip(data["idle"], COUNTS, strict=True):
        require(type(entry["peers"]) is int and entry["peers"] == count, "unexpected peer count")
    for entry in [*data["idle"], data["pressure"]]:
        rss, peak = entry["rss_kib"], entry["peak_kib"]
        require(type(rss) is int and type(peak) is int and 0 < rss <= peak, "invalid admission RSS")
        label = "Idle after retry" if "peers" in entry else "64 partial requests"
        lines.append(f"| {label} | {entry.get('peers', PEERS)} | {rss} | {peak} |")
    lines += ["", f"All {PEERS} accepted sockets inherited TCP_NODELAY and SO_KEEPALIVE. "
              f"With {SLOTS} partial frames occupying the pool, {len(data['busy_ns'])} sequential attempts "
              f"returned Busy at p50 {times['p50_ns']/1000:.1f} µs and p99 {times['p99_ns']/1000:.1f} µs. "
              "Retrying the same update after drain produced exactly one new durable version.",
              "", "This diagnostic checks accepted socket options with a Linux link wrapper. "
              "RSS excludes kernel socket buffers. Sequential refusal latency includes transfer of the full "
              "12,020-byte frame. This does not measure simultaneous write capacity or transaction pooling."]
    return "\n".join(lines)
