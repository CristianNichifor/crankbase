# SPDX-License-Identifier: Apache-2.0
"""Scheduled TCP projections against one warmed, pinned Column generation."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from functools import lru_cache
from hashlib import sha256
from select import select
import socket
import struct
import subprocess
from time import perf_counter_ns

from latency import describe, worker_command
from mvp import COLUMNS, PROFILES, projected
from resident import prepare, serve

CLIENTS = (1, 4)
COLUMNS_READ = (1, COLUMNS - 1, 2, COLUMNS // 2)
WAVES = {"smoke": 20, "chunk": 400}
PERIOD_NS = 5_000_000
DRAIN_NS = 15_000_000_000
REPLY = struct.Struct("<6Q")
TAIL = 255
MAX_CHECKPOINTS = 512


def answers(profile):
    rows = PROFILES[profile] + 1
    return {col: REPLY.pack(*map(int, projected(rows, col).splitlines())).hex() for col in COLUMNS_READ}


def column(wave, client):
    return COLUMNS_READ[(wave + client) % len(COLUMNS_READ)]


def warm(peer, col):
    peer.sendall(struct.pack("<H", col))
    data = bytearray()
    while len(data) < REPLY.size:
        part = peer.recv(REPLY.size - len(data))
        if not part:
            raise EOFError("short warm-up reply")
        data.extend(part)
    return data.hex()


def evidence(warmup, streams):
    digest = sha256()
    delays = []
    for first, stream in zip(warmup, streams, strict=True):
        digest.update(bytes.fromhex(first))
        for sample in stream:
            digest.update(bytes.fromhex(sample["reply"]))
            delays.append(sample["end_ns"] - sample["due_ns"])
    return dict(reply_sha256=digest.hexdigest(), latency=describe(delays))


def trial(peers, waves, oracle, launch=None):
    warmup = [warm(peer, column(0, i)) for i, peer in enumerate(peers)]
    if warmup != [oracle[column(0, i)] for i in range(len(peers))]:
        raise ValueError("warm-up differs from oracle")
    streams = [[] for _ in peers]
    buffers = [bytearray() for _ in peers]
    received = [0 for _ in peers]
    wave = 0
    start = perf_counter_ns()
    if launch is not None:
        launch(start)
    limit = waves * PERIOD_NS + DRAIN_NS
    # Keep every original due time, even if the driver falls behind.
    # Up to 800 request bytes per peer can be outstanding on the chunk run.
    while min(received) < waves:
        now = perf_counter_ns() - start
        if now >= limit:
            raise TimeoutError("scheduled reads did not drain")
        if wave < waves and now >= wave * PERIOD_NS:
            due = wave * PERIOD_NS
            for i, peer in enumerate(peers):
                col = column(wave, i)
                request = struct.pack("<H", col)
                send = perf_counter_ns() - start
                peer.sendall(request)
                streams[i].append(dict(column=col, due_ns=due, send_ns=send, deadline_ns=due + PERIOD_NS))
            wave += 1
        wake = wave * PERIOD_NS if wave < waves else limit
        timeout = max(0, wake - (perf_counter_ns() - start)) / 1e9
        ready, _, _ = select(peers, [], [], timeout)
        for peer in ready:
            i = peers.index(peer)
            buf = buffers[i]
            part = peer.recv(REPLY.size - len(buf))
            if not part or received[i] >= wave:
                raise ValueError("missing or unexpected projection reply")
            buf.extend(part)
            if len(buf) == REPLY.size:
                end = perf_counter_ns() - start
                sample = streams[i][received[i]]
                sample.update(end_ns=end, missed=end > sample["deadline_ns"], reply=buf.hex())
                if sample["reply"] != oracle[sample["column"]]:
                    raise ValueError("scheduled projection differs from oracle")
                buf.clear()
                received[i] += 1
    return dict(warmup=warmup, streams=streams, **evidence(warmup, streams))


def payload():
    row = struct.Struct(f"<{COLUMNS}Q")
    return b"".join(row.pack(*(i * COLUMNS + j for j in range(COLUMNS))) for i in range(TAIL))


@lru_cache(maxsize=1)
def restored_digest():
    return sha256(payload()).hexdigest()


def checkpoints(origin, window_ns, folder, executable):
    command = worker_command(executable)
    times = []
    while len(times) < MAX_CHECKPOINTS:
        start = perf_counter_ns() - origin
        if start >= window_ns:
            break
        output = subprocess.check_output(command, cwd=folder, timeout=30)
        end = perf_counter_ns() - origin
        if output != f"{TAIL}\n".encode():
            raise ValueError("unexpected checkpoint reply")
        times.append(dict(start_ns=start, end_ns=end, rows=int(output)))
    return times


def interference(peer, waves, oracle, folder, bins):
    folder.mkdir()
    raw = payload()
    packet = struct.pack("<4sHHIQ", b"CBH1", COLUMNS, 0, TAIL, 1) + raw
    if subprocess.check_output([bins["hybrid"]], cwd=folder, input=packet, timeout=30) != f"{TAIL}\n".encode():
        raise ValueError("Hybrid tail was not acknowledged")
    control = trial([peer], waves, oracle)
    with ThreadPoolExecutor(1) as pool:
        def launch(origin):
            nonlocal worker
            worker = pool.submit(checkpoints, origin, waves * PERIOD_NS, folder, bins["checkpoint"])

        worker = None
        background = trial([peer], waves, oracle, launch)
        times = worker.result()
    restored = subprocess.check_output([bins["restore"]], cwd=folder, timeout=30)
    if restored != raw:
        raise ValueError("restored tail differs from submitted rows")
    return dict(control=control, background=background, checkpoints=times,
                checkpoint_bytes=(folder / "HYBRID.CHECKPOINT").stat().st_size,
                restore_sha256=sha256(restored).hexdigest())


def collect(work, compiler, bins, profile):
    prepare(work, bins["loader"], profile)
    oracle = answers(profile)
    with serve(compiler, bins["server"], work) as (first, _), ExitStack() as stack:
        peers = [first]
        trials = []
        for count in CLIENTS:
            while len(peers) < count:
                peer = stack.enter_context(socket.create_connection(first.getpeername(), timeout=15))
                peer.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                peers.append(peer)
            trials.append(trial(peers, WAVES[profile], oracle))
        pair = interference(first, WAVES[profile], oracle, work / "adjacent", bins)
    return dict(profile=profile, period_ns=PERIOD_NS, trials=trials, interference=pair)


def report(trial, count, waves, oracle, label=None):
    if trial["warmup"] != [oracle[column(0, i)] for i in range(count)]:
        raise ValueError("incorrect warm-up replies")
    streams = trial["streams"]
    if not isinstance(streams, list) or len(streams) != count:
        raise ValueError("unexpected client count")
    for stream in streams:
        if not isinstance(stream, list) or len(stream) != waves:
            raise ValueError("missing or extra scheduled requests")

    latencies, delays = [], []
    missed = last_send = 0
    completed = [0] * count
    for wave in range(waves):
        due = wave * PERIOD_NS
        for i, stream in enumerate(streams):
            sample = stream[wave]
            col = column(wave, i)
            if type(sample["column"]) is not int or sample["column"] != col or sample["reply"] != oracle[col]:
                raise ValueError("scheduled projection differs from oracle")
            if any(type(sample[key]) is not int for key in ("due_ns", "deadline_ns", "send_ns", "end_ns")):
                raise ValueError("invalid read timestamp")
            send, end = sample["send_ns"], sample["end_ns"]
            if (sample["due_ns"] != due or sample["deadline_ns"] != due + PERIOD_NS
                    or not max(last_send, due) <= send < end <= waves * PERIOD_NS + DRAIN_NS
                    or end <= completed[i] or sample["missed"] is not (end > due + PERIOD_NS)):
                raise ValueError("inconsistent read schedule")
            last_send = send
            completed[i] = end
            latencies.append(end - due)
            delays.append(send - due)
            missed += sample["missed"]
    elapsed = max(waves * PERIOD_NS, max(completed))
    throughput = len(latencies) * 1e9 / elapsed
    for key, value in evidence(trial["warmup"], streams).items():
        if trial[key] != value:
            raise ValueError("scheduled digest or latency differs from raw replies")
    percentile = " | ".join(f"{trial['latency'][k] / 1e6:.3f}" for k in ("p50_ns", "p95_ns", "p99_ns"))
    return (f"| {label or count} | {len(latencies)} | {throughput:.1f} | {percentile} | "
            f"{missed} | {max(delays) / 1e6:.3f} |")


def compare(pair, waves, oracle):
    lines = ["### Column reads with adjacent Hybrid checkpoints", "",
             "| One client | Replies | Replies/s | p50 ms | p95 ms | p99 ms | Late replies | Max send lag ms |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for key in ("control", "background"):
        lines.append(report(pair[key], 1, waves, oracle, key))
    if (type(pair["checkpoint_bytes"]) is not int or pair["checkpoint_bytes"] != 88 + TAIL * COLUMNS * 8
            or pair["restore_sha256"] != restored_digest()):
        raise ValueError("unexpected restored checkpoint")
    stream = pair["background"]["streams"][0]
    times = pair["checkpoints"]
    if not isinstance(times, list) or not 1 <= len(times) <= MAX_CHECKPOINTS:
        raise ValueError("missing or excessive checkpoint activity")
    previous = overlaps = completed = 0
    window = waves * PERIOD_NS
    for sample in times:
        start, end = sample["start_ns"], sample["end_ns"]
        if (type(start) is not int or type(end) is not int or not previous <= start < end or start >= window
                or type(sample["rows"]) is not int or sample["rows"] != TAIL):
            raise ValueError("invalid checkpoint interval")
        previous = end
        completed += end <= window
        overlaps += any(start < s["end_ns"] and s["send_ns"] < end for s in stream)
    if not overlaps:
        raise ValueError("checkpoint windows did not overlap reads")
    baseline = pair["control"]["latency"]["p99_ns"]
    loaded = pair["background"]["latency"]["p99_ns"]
    verdict = "at or above" if 100 * loaded >= 115 * baseline else "within"
    lines += ["", f"One paired trial on the same connection, control first. The scheduled p99 changed "
              f"by {(loaded - baseline) * 100 / baseline:+.2f}% ({verdict} the +15% threshold). "
              "This shared-host observation does not establish a regression or a performance guarantee.",
              "", f"{len(times)} successful checkpoint processes launched during the scheduled window. "
              f"{completed} finished within it and {overlaps} process intervals overlapped at least one "
              "read from send through reply. Intervals include startup and exit. The adjacent store held "
              "255 rows × 1,500 columns. The final restored bytes matched the original rows. This measures "
              "interference across independent stores and omits 65,536-row compaction."]
    return lines


def render(data, profile):
    if (profile not in WAVES or data["profile"] != profile or type(data["period_ns"]) is not int
            or data["period_ns"] != PERIOD_NS or not isinstance(data["trials"], list)
            or len(data["trials"]) != len(CLIENTS)):
        raise ValueError("unexpected scheduled projection workload")
    oracle = answers(profile)
    waves = WAVES[profile]
    lines = ["### Scheduled Column projections over loopback", "",
             "| Clients | Replies | Replies/s | p50 ms | p95 ms | p99 ms | Late replies | Max send lag ms |",
             "| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for entry, count in zip(data["trials"], CLIENTS):
        lines.append(report(entry, count, waves, oracle))
    lines += ["", f"One server and pinned snapshot, one then four persistent clients. Each client schedules "
              f"{waves} reads at 5 ms intervals (200/s), starting together after one warm-up per connection "
              "in each trial. Requests can pipeline. Every reply must match the oracle.",
              "", "Latency runs from scheduled arrival to complete reply, including Python driver delay. "
              "Late replies exceed 5 ms. Send lag measures delay before submission. Throughput includes "
              "the full scheduled window and any drain. These short trials exercise a serial server and "
              "four rotating columns under a fixed offered load. They do not establish maximum capacity."]
    lines += ["", *compare(data["interference"], waves, oracle)]
    return "\n".join(lines)
