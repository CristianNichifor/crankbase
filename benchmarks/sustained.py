# SPDX-License-Identifier: Apache-2.0
"""Scheduled full-width inserts and updates on one uninterrupted writer per client count."""

from contextlib import ExitStack
import hashlib
from pathlib import Path
import socket
import struct
import subprocess
from tempfile import TemporaryDirectory

from latency import check_masks, worker_command, writer_masks
from resident import serve
from stress import HEADER, REPLY, WIDTH, connections, digest, drive, max_pending, summarize, verify_schedule
from test_row import checksum


CLIENTS = (16, 32, 64)
PERIOD = 10_000_000
DRAIN = 90_000_000_000
LIMIT = 65_536
FRAME_BYTES = HEADER.size + WIDTH * 8
VALUES = struct.pack("<1498Q", *range(2, WIDTH))


def packet(key, version, sequence=0):
    return HEADER.pack(b"CBU1", WIDTH, 0, 1, sequence) + struct.pack("<QQ", key, version) + VALUES


def waves(profile, count):
    if profile == "smoke":
        return 20
    if profile == "chunk":
        return 1024 if count == 64 else 256
    raise ValueError("unexpected sustained profile")


def sample_points(rows):
    return sorted({1, rows, *range(256, rows, 256)})


def probe(peer, version):
    peer.settimeout(15)
    peer.sendall(packet(0, version))
    reply = bytearray()
    while len(reply) < REPLY.size:
        part = peer.recv(REPLY.size - len(reply))
        if not part:
            raise EOFError("versioned writer disconnected at capacity")
        reply.extend(part)
    return reply.hex()


def trial(root, compiler, bins, count, rounds, *, period=PERIOD, stdout=None, stderr=None):
    folder = root / "store"
    folder.mkdir(parents=True)
    children = []
    rows = count * rounds
    points = sample_points(rows)
    with serve(compiler, bins["updates"], root, places=count, on_start=children.append,
               stdout=stdout, stderr=stderr) as (first, _), ExitStack() as stack:
        peers = connections(first, stack, count)
        nodelay = [peer.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY) for peer in peers]
        if nodelay != [1] * count:
            raise ValueError("client TCP_NODELAY is disabled")
        masks = writer_masks(children[0].pid)
        data = drive(peers, period, children[0].pid, rows=rows, drain=DRAIN, sample_at=set(points),
                     request=lambda i: packet(i % count, i // count + 1))
        busy = probe(first, rounds + 1) if rows == LIMIT else None
        retry = probe(first, rounds)
    # The independent current process replays the committed prefix, including
    # native FNV validation, before emitting the latest values in key order.
    current = subprocess.check_output(worker_command(bins["current"]), cwd=folder, timeout=120)
    head = (folder / "VERSIONS.MANIFEST").read_bytes()
    wal = folder / "VERSIONS.WAL"
    with wal.open("rb") as stream:
        actual = hashlib.file_digest(stream, "sha256").hexdigest()
    data.update(cpu_masks=masks, client_nodelay=nodelay, clients=count, waves=rounds, busy=busy, retry=retry,
                memory_after=points, manifest=head.hex(), manifest_sha256=digest(head), current_sha256=digest(current),
                wal_bytes=wal.stat().st_size, wal_sha256=actual)
    data["metrics"] = metrics(data, count, rounds, period=period)
    return data


def metrics(data, count, rounds, *, period=PERIOD):
    rows = count * rounds
    points = sample_points(rows)
    if data["clients"] != count or data["waves"] != rounds or data["memory_after"] != points:
        raise ValueError("changed request or memory schedule")
    flags = data.get("client_nodelay")
    if flags != [1] * count or any(type(v) is not int for v in flags):
        raise ValueError("unexpected client TCP_NODELAY trace")
    records, groups = verify_schedule(data, count, period, rows, len(points), DRAIN)
    samples = data["samples"]
    if (data["busy"] != (REPLY.pack(0, rows).hex() if rows == LIMIT else None)
            or data["retry"] != REPLY.pack(samples[-count]["sequence"], rows).hex()):
        raise ValueError("capacity or exact update retry mismatch")

    # Rebuild the durable byte stream from observed sequence assignments. Keep
    # one expected packet at a time even for the 788 MB full trial.
    wal = hashlib.sha256()
    for sequence, slot in enumerate(records, 1):
        wal.update(packet(slot % count, slot // count + 1, sequence))
    current = hashlib.sha256()
    for key, sample in enumerate(samples[-count:]):
        current.update(packet(key, rounds, sample["sequence"]))
    if (data["wal_bytes"] != rows * FRAME_BYTES or data["wal_sha256"] != wal.hexdigest()
            or data["current_sha256"] != current.hexdigest()):
        raise ValueError("WAL or replayed versions differ from scheduled updates")
    head = bytes.fromhex(data["manifest"])
    if (len(head) != 64 or digest(head) != data["manifest_sha256"]
            or struct.unpack_from("<6Q", head) != (0x314D5643, 1, rows * FRAME_BYTES, WIDTH, rows, 64)
            or struct.unpack_from("<Q", head, 56)[0] != checksum(head[:56])):
        raise ValueError("invalid version manifest")
    elapsed = max(rounds * period, max(s["end_ns"] for s in samples))
    result = summarize([data], groups, samples, elapsed, max_pending(samples))
    result.update(elapsed_ns=elapsed, inserts=count, updates=rows - count)
    return result


def collect(work, compiler, bins, profile):
    runs = []
    for count in CLIENTS:
        # Keep the last store available for the subsequent Column handoff.
        if count == 64:
            run = trial(work / "64", compiler, bins, count, waves(profile, count))
        else:
            with TemporaryDirectory(dir=work) as directory:
                run = trial(Path(directory), compiler, bins, count, waves(profile, count))
        runs.append(run)
    return dict(profile=profile, period_ns=PERIOD, heap_limit_bytes=8 * 1024**2, runs=runs)


def verify_placements(data, plan):
    runs = list(data["sustained"]["runs"])
    runs.extend(run["observation"] for run in data["caps"]["runs"])
    for trial in data["timing"]["trials"]:
        for pair in trial["pairs"]:
            runs.extend((pair["control"], pair["probe"]))
    for run in runs:
        check_masks(run.get("cpu_masks", {}), plan)
    return (f"All {len(runs)} sustained, cap and timing trials checked server and driver "
            "thread CPU masks after connecting and before timed writes.")


def render(data, profile):
    if data["profile"] != profile or data["period_ns"] != PERIOD or data["heap_limit_bytes"] != 8 * 1024**2:
        raise ValueError("wrong sustained write profile")
    lines = ["### CVM1 control · Hybrid TCP inserts and versioned updates", "",
             "| Peers | Writes | Window s | Writes/s | p50 ms | p95 ms | p99 ms | p99.9 ms | Max ms | Writes/commit | Targets |",
             "| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |"]
    queues = ["| Peers | Outstanding peak | Late ≥6 ms | Max send lag ms | Peak client outq B | First / last / peak RSS MiB |",
              "| ---: | ---: | ---: | ---: | ---: | ---: |"]
    for count, run in zip(CLIENTS, data["runs"], strict=True):
        rounds = waves(profile, count)
        result = metrics(run, count, rounds)
        if result != run["metrics"]:
            raise ValueError("sustained metrics disagree with observed updates")
        latency = result["latency"]
        verdict = "Met" if latency["p50_ns"] < 1_500_000 and latency["p99_ns"] < 6_000_000 else "Missed"
        times = " | ".join(f"{latency[k + '_ns']/1e6:.3f}" for k in ("p50", "p95", "p99", "p999", "max"))
        lines.append(f"| {count} | {count * rounds:,} | {result['elapsed_ns']/1e9:.3f} | "
                     f"{result['replies_per_second']:.0f} | {times} | "
                     f"{result['group_commit_avg_batch_size']:.2f} | {verdict} |")
        memory = run["memory"]
        queues.append(f"| {count} | {result['max_due_pending']} | {result['late_6ms']} | "
                      f"{result['max_send_lag_ns']/1e6:.3f} | {result['max_client_outq_bytes']} | "
                      f"{memory[0]['rss_kib']/1024:.2f} / {memory[-1]['rss_kib']/1024:.2f} / "
                      f"{result['peak_rss_kib']/1024:.2f} |")
    lines.extend(["", *queues, "",
                  "Each trial uses one writer and one store without resets. Each peer inserts one key then "
                  "increments its version every 10 ms. All 1,500 u64 cells travel over loopback. "
                  "Columns after the key and version hold their column index. Latency includes driver lag "
                  "from each scheduled arrival through the durable reply. The targets are p50 < 1.5 ms "
                  "and p99 < 6 ms. Rates include drain time and exclude connection setup and post-run checks.",
                  "", "RSS samples follow the first reply, each 256 replies and the last reply. Peak uses "
                  "the Linux process high-water mark. Outstanding work includes unsent arrivals. Client "
                  "output queues are sampled after sending. Replay checks every assigned sequence, "
                  "the WAL hash, manifest and latest values after reopening. "
                  "These finite append-only histories use distinct keys per peer and measure no same-key contention."])
    if profile == "chunk":
        lines.append("The 64-peer run filled the 65,536-frame store. One further update returned busy "
                     "and an exact retry succeeded on that connection.")
    return "\n".join(lines)
