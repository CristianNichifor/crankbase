# SPDX-License-Identifier: Apache-2.0
"""Closed-loop native SQL over a single pgwire connection to the resident store."""

from hashlib import sha256
import struct
from time import perf_counter_ns

import latency
from mvp import COLUMNS, PROFILES, projected
from summary import require
from test_pgwire import START, expected, frame, query

SQL = f"SELECT SUM(c{COLUMNS - 1}) FROM data WHERE c0 < "
READY = frame(b"Z", b"I")
SYNC = frame(b"S")
NAME = b"wide\0"
PATHS = ("simple", "prepared")
SAMPLES = {"smoke": 4, "chunk": 200}


def bound(value):
    # Bind an unnamed portal with one binary BIGINT and a text result.
    parameter = struct.pack("!HHHIqH", 1, 1, 1, 8, value, 0)
    return frame(b"B", b"\0" + NAME + parameter) + frame(b"E", bytes(5)) + SYNC


def protocol(profile):
    """Build byte-exact expectations from the independent persisted row model."""
    rows = PROFILES[profile] + 1
    _, selected, total, *_ = map(int, projected(rows, COLUMNS - 1).splitlines())
    handshake = frame(b"R", bytes(4)) + b"".join(frame(b"S", setting + b"\0") for setting in (
        b"client_encoding\0UTF8", b"server_encoding\0UTF8",
        b"standard_conforming_strings\0on", b"integer_datetimes\0on")) + READY
    denied = frame(b"E", b"SERROR\0C42501\0Maccess denied\0\0") + READY
    params = struct.pack("!HI", 1, 20)
    parse = frame(b"P", NAME + SQL.encode() + b"$1\0" + params) + frame(b"D", b"S" + NAME) + SYNC
    description, row, complete = (frame(*item) for item in expected(b"sum", [total]))
    prepared = frame(b"1") + frame(b"t", params) + description + READY
    # Change the bound once before the warm-ups to catch a stale parameter.
    check_total = sum((17 * i + 7 + 31 * (COLUMNS - 1)) % 1024
                      for i in range(rows) if (17 * i + 7) % 1024 < 128)
    check = frame(*expected(b"sum", [check_total])[1])
    packets = {
        "startup": (START, handshake),
        "denied": (query(b"SELECT c1 FROM data LIMIT 1"), denied),
        "parse": (parse, prepared),
        "rebind": (bound(128), frame(b"2") + check + complete + READY),
        "simple": (query((SQL + "256").encode()), description + row + complete + READY),
        "prepared": (bound(256), frame(b"2") + row + complete + READY),
    }
    return dict(sql=SQL + "256", rows=rows, selected=selected, total=total), packets


def order(profile):
    # Two adjacent pairs reverse the order. The statement survives simple Query.
    return ("simple", "prepared", "prepared", "simple") * (SAMPLES[profile] // 2)


def exchange(peer, request, size):
    reply = bytearray(size)
    view = memoryview(reply)
    start = perf_counter_ns()
    peer.sendall(request)
    while view:
        count = peer.recv_into(view)
        if not count:
            raise EOFError("short pgwire latency reply")
        view = view[count:]
    return reply, perf_counter_ns() - start


def percentiles(samples):
    result = {}
    for path in PATHS:
        stats = latency.describe([ns for name, ns in samples if name == path])
        result[path] = {k: stats[k] for k in ("p50_ns", "p95_ns", "p99_ns", "max_ns")}
    return result


def collect(serve, compiler, binary, root, profile, plan):
    workload, packets = protocol(profile)
    requests, replies = sha256(), sha256()
    children = []

    def measure(name):
        request, expected_reply = packets[name]
        reply, elapsed = exchange(peer, request, len(expected_reply))
        require(reply == expected_reply, f"incorrect pgwire {name} reply")
        requests.update(request)
        replies.update(reply)
        return elapsed

    with latency.pinned(plan), serve(compiler, binary, root, places=1, on_start=children.append,
                                     tune_listener=True) as (peer, _):
        for name in packets:
            measure(name)
        masks = [latency.writer_masks(children[0].pid)]
        samples = [[name, measure(name)] for name in order(profile)]
        masks.append(latency.writer_masks(children[0].pid))
        peer.sendall(frame(b"X"))
        require(peer.recv(1) == b"", "unexpected trailing pgwire reply")
    return dict(workload=workload, affinity=plan, masks=masks, samples=samples, latency=percentiles(samples),
                request_sha256=requests.hexdigest(), reply_sha256=replies.hexdigest())


def render(data, profile):
    workload, packets = protocol(profile)
    require(isinstance(data, dict) and data.get("workload") == workload, "incorrect SQL workload")
    require(all(type(data["workload"][k]) is type(v) for k, v in workload.items()), "bad SQL workload type")
    schedule = order(profile)
    samples = data["samples"]
    require(isinstance(samples, list) and len(samples) == len(schedule), "incomplete pgwire samples")
    for path, pair in zip(schedule, samples, strict=True):
        require(isinstance(pair, list) and len(pair) == 2 and pair[0] == path, "pgwire order differs")
    measured = percentiles(samples)
    require(data.get("latency") == measured and all(type(n) is int for group in data["latency"].values()
                                                   for n in group.values()), "incorrect pgwire quantiles")
    for i, key in enumerate(("request_sha256", "reply_sha256")):
        digest = sha256()
        for name in (*packets, *schedule):
            digest.update(packets[name][i])
        require(data.get(key) == digest.hexdigest(), "incorrect pgwire transcript")
    plan = data["affinity"]
    latency.describe_placement(plan)
    require(isinstance(data["masks"], list) and len(data["masks"]) == 2, "missing pgwire affinity")
    for mask in data["masks"]:
        latency.check_masks(mask, plan)
    server, client = plan["server"], plan["client"]
    cores = [plan["siblings"][str(cpu)] for cpu in (server, client)]
    placement = "unknown topology" if "unknown" in cores else (
        "shared reported core" if cores[0] == cores[1] else "distinct reported cores")
    lines = ["### Native SQL over pgwire", "",
             f"`{workload['sql']}` over {workload['rows']:,} rows × {COLUMNS:,} columns. "
             f"The row model selected {workload['selected']:,} rows and verified SUM = {workload['total']:,}.", "",
             "| Loopback | Samples | p50 ms | p95 ms | p99 ms | Max ms | p99 < 2 ms |",
             "| --- | ---: | ---: | ---: | ---: | ---: | --- |"]
    for path, label in zip(PATHS, ("Simple Query", "Prepared Bind + Execute + Sync"), strict=True):
        stats = measured[path]
        cells = " | ".join(f"{stats[key]/1e6:.3f}" for key in ("p50_ns", "p95_ns", "p99_ns", "max_ns"))
        gate = "Met" if stats["p99_ns"] < 2_000_000 else "Missed"
        lines.append(f"| {label} | {SAMPLES[profile]} | {cells} | {gate if profile == 'chunk' else 'Smoke only'} |")
    lines += ["", f"Driver CPU {client}, server CPU {server} ({placement}). "
              "One warm connection, alternating order, TCP_NODELAY on client and listener. "
              "Each sample spans a prebuilt request send through idle ReadyForQuery, including a text BIGINT result. "
              "Startup, one named Parse and Describe, policy and rebind checks and one warm-up per path are excluded. "
              "All replies matched byte for byte. This closed-loop trial measures neither saturation nor driver-library overhead."]
    return "\n".join(lines)
