# SPDX-License-Identifier: Apache-2.0
"""Bounded open-loop Hybrid inserts over persistent Linux TCP connections."""

from contextlib import ExitStack
from fcntl import ioctl
import hashlib
from pathlib import Path
from select import select
import socket
import struct
from termios import TIOCOUTQ
from time import perf_counter_ns

from latency import describe
from resident import serve
from test_hybrid import manifest

ROWS = 256
WIDTH = 1500
PERIOD = 4_000_000
DRAIN = 15_000_000_000
MODES = ((16, PERIOD), (32, PERIOD), (64, PERIOD), (64, 0))
EPOCHS = {"smoke": 1, "chunk": 4}
HEADER = struct.Struct("<4sHHIQ")
REPLY = struct.Struct("<QQ")
VALUES = struct.pack("<1499Q", *range(1, WIDTH))


def packet(token, sequence=0):
    magic = b"CBH1" if sequence else b"CBA1"
    return HEADER.pack(magic, WIDTH, 0, 1, sequence) + struct.pack("<Q", token) + VALUES


def digest(data):
    return hashlib.sha256(data).hexdigest()


def memory(pid):
    fields = {}
    for line in Path(f"/proc/{pid}/status").read_text().splitlines():
        if line.startswith(("VmHWM:", "VmRSS:")):
            key, value, unit = line.split()
            if unit != "kB":
                raise ValueError("unexpected Linux RSS unit")
            fields[key[:-1]] = int(value)
    return dict(rss_kib=fields["VmRSS"], peak_kib=fields["VmHWM"])


def due_time(slot, count, period, staggered):
    # All requests retain their original per-peer cadence. Offset each
    # peer's first arrival by its fraction of a wave when staggered.
    return slot * period // count if staggered else slot // count * period


def drive(peers, period, pid, *, rows=None, request=None, sample_at=None, drain=DRAIN, on_sample=None,
          staggered=False):
    """Keep immutable due times even if the driver or a socket falls behind."""
    count = len(peers)
    if rows is None:
        rows = ROWS
    if sample_at is None:
        sample_at = (1, rows // 2, rows)
    index = {peer: i for i, peer in enumerate(peers)}
    # Larger runs construct one outstanding buffer per sender. Keep the
    # original 256-insert workload prebuilt outside its timed window.
    prepared = [packet(i + 1) for i in range(rows)] if request is None else None
    requests = [None] * count
    samples = [dict(due_ns=due_time(i, count, period, staggered)) for i in range(rows)]
    sending = list(range(count))
    receiving = list(range(count))
    partial = [bytearray() for _ in peers]
    replies = [None] * rows
    rss = []
    completed = 0
    limit = samples[-1]["due_ns"] + drain
    start = perf_counter_ns()
    while completed < rows:
        now = perf_counter_ns() - start
        if now >= limit:
            raise TimeoutError("Hybrid write deadline exceeded")
        wake = limit
        readable, writable = [], []
        for i, peer in enumerate(peers):
            if receiving[i] < sending[i]:
                readable.append(peer)
            if sending[i] < rows:
                due = samples[sending[i]]["due_ns"]
                if due <= now:
                    writable.append(peer)
                else:
                    wake = min(wake, due)
        ready, available, _ = select(readable, writable, [], (wake - now) / 1e9)
        for peer in ready:
            i = index[peer]
            part = peer.recv(REPLY.size - len(partial[i]))
            if not part:
                raise EOFError("Hybrid server dropped a scheduled insert")
            partial[i].extend(part)
            if len(partial[i]) == REPLY.size:
                end = perf_counter_ns() - start
                slot = receiving[i]
                replies[slot] = bytes(partial[i])
                seq, high = REPLY.unpack(partial[i])
                samples[slot].update(end_ns=end, sequence=seq, high=high)
                partial[i].clear()
                receiving[i] += count
                completed += 1
                if completed in sample_at:
                    rss.append(memory(pid))
                    if on_sample is not None:
                        on_sample(completed)
        for peer in available:
            i = index[peer]
            slot = sending[i]
            sample = samples[slot]
            if requests[i] is None:
                requests[i] = memoryview(prepared[slot] if request is None else request(slot))
            before = perf_counter_ns() - start
            try:
                sent = peer.send(requests[i])
            except BlockingIOError:
                continue
            if sent == 0:
                raise EOFError("short Hybrid send")
            sample.setdefault("send_ns", before)
            requests[i] = requests[i][sent:]
            if not requests[i]:
                requests[i] = None
                sample["submitted_ns"] = perf_counter_ns() - start
                sample["outq_bytes"] = struct.unpack("i", ioctl(peer, TIOCOUTQ, bytes(4)))[0]
                sending[i] += count
    return dict(start_ns=start, samples=samples, reply_sha256=digest(b"".join(replies)), memory=rss)


def overflow(peers):
    # Outside the timed window, reject the 257th distinct row. A live peer
    # must still resolve an exact retry against the unchanged durable prefix.
    full, retry = peers[:2]
    full.settimeout(10)
    retry.settimeout(10)
    full.sendall(packet(ROWS + 1))
    if full.recv(1):
        raise ValueError("unexpected acknowledgement past Hybrid capacity")
    retry.sendall(packet(2))
    ack = bytearray()
    while len(ack) < REPLY.size:
        part = retry.recv(REPLY.size - len(ack))
        if not part:
            raise EOFError("unaffected peer closed after capacity rejection")
        ack.extend(part)
    return dict(rejected_token=ROWS + 1, retry_token=2, retry_ack=ack.hex())


def connections(first, stack, count):
    peers = [first]
    for _ in range(count - 1):
        peer = stack.enter_context(socket.create_connection(first.getpeername(), timeout=10))
        peer.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        peers.append(peer)
    for peer in peers:
        peer.setblocking(False)
    return peers


def epoch(root, compiler, binary, count, period):
    folder = root / "store"
    folder.mkdir(parents=True)
    children = []
    with serve(compiler, binary, root, places=count, on_start=children.append) as (first, _), ExitStack() as stack:
        peers = connections(first, stack, count)
        result = drive(peers, period, children[0].pid)
        result["overflow"] = overflow(peers)
    for name in ("WAL", "MANIFEST"):
        path = folder / f"HYBRID.{name}"
        result[name.lower() + "_sha256"] = digest(path.read_bytes())
    return result


def verify_schedule(data, count, period, rows, memory_samples, drain=DRAIN, *, base=0, staggered=False):
    samples = data["samples"]
    if len(samples) != rows or len(data["memory"]) != memory_samples:
        raise ValueError("incomplete Hybrid stress epoch")
    for record in data["memory"]:
        if any(type(record[k]) is not int or record[k] <= 0 for k in ("peak_kib", "rss_kib")):
            raise ValueError("invalid server RSS")
    limit = due_time(rows - 1, count, period, staggered) + drain
    records, groups = [None] * rows, []
    replies = bytearray()
    for i, s in enumerate(samples):
        if any(type(s[k]) is not int for k in ("due_ns", "send_ns", "submitted_ns", "outq_bytes",
                                              "end_ns", "sequence", "high")):
            raise ValueError("invalid stress sample")
        due = due_time(i, count, period, staggered)
        seq, high = s["sequence"], s["high"]
        if (s["due_ns"] != due or not due <= s["send_ns"] <= s["submitted_ns"] < s["end_ns"]
                or s["end_ns"] > limit or s["outq_bytes"] < 0):
            raise ValueError("invalid scheduled timestamps or socket queue")
        if i >= count:
            prev = samples[i - count]
            if prev["submitted_ns"] > s["send_ns"] or prev["end_ns"] >= s["end_ns"] or prev["high"] >= seq:
                raise ValueError("out-of-order TCP stream")
        if not base < seq <= high <= base + rows or records[seq - base - 1] is not None:
            raise ValueError("invalid or duplicate Hybrid sequence")
        records[seq - base - 1] = i
        replies.extend(REPLY.pack(seq, high))
    at = 0
    while at < rows:
        end = samples[records[at]]["high"] - base
        group = [samples[k] for k in records[at:end]]
        if end - at > count or any(s["high"] != base + end for s in group):
            raise ValueError("inconsistent durable group")
        if max(s["send_ns"] for s in group) >= min(s["end_ns"] for s in group):
            raise ValueError("group acknowledged before submission")
        groups.append(end - at)
        at = end
    if digest(replies) != data["reply_sha256"]:
        raise ValueError("Hybrid reply digest mismatch")
    return records, groups


def verify_epoch(data, count, period):
    records, groups = verify_schedule(data, count, period, ROWS, 3)
    samples = data["samples"]
    if data["overflow"] != dict(rejected_token=ROWS + 1, retry_token=2,
                                retry_ack=REPLY.pack(samples[1]["sequence"], ROWS).hex()):
        raise ValueError("capacity rejection or retry mismatch")
    wal = b"".join(packet(i + 1, seq) for seq, i in enumerate(records, 1))
    if (digest(wal) != data["wal_sha256"]
            or digest(manifest(wal, WIDTH, ROWS, ROWS)) != data["manifest_sha256"]):
        raise ValueError("Hybrid replies or persisted files differ from the insert model")
    return groups


def max_pending(samples):
    events = []
    for sample in samples:
        events.extend(((sample["due_ns"], 1), (sample["end_ns"], -1)))
    queue = pending = 0
    for _, change in sorted(events):
        queue += change
        pending = max(pending, queue)
    return pending


def metrics(epochs, count, period):
    groups, samples = [], []
    elapsed = pending = 0
    for data in epochs:
        groups.extend(verify_epoch(data, count, period))
        pending = max(pending, max_pending(data["samples"]))
        elapsed += max(ROWS // count * period, max(s["end_ns"] for s in data["samples"]))
        samples.extend(data["samples"])
    return summarize(epochs, groups, samples, elapsed, pending)


def summarize(epochs, groups, samples, elapsed, pending):
    times = [s["end_ns"] - s["due_ns"] for s in samples]
    return dict(latency=describe(times), commits=len(groups), group_sizes=groups,
                group_commit_avg_batch_size=len(times) / len(groups), checkpoint_count=0,
                replies_per_second=len(times) * 1e9 / elapsed, late_6ms=sum(t >= 6_000_000 for t in times),
                max_due_pending=pending, max_send_lag_ns=max(s["send_ns"] - s["due_ns"] for s in samples),
                max_client_outq_bytes=max(s["outq_bytes"] for s in samples),
                peak_rss_kib=max(m["peak_kib"] for e in epochs for m in e["memory"]))


def collect(work, compiler, bins, profile):
    runs = [dict(clients=c, period_ns=p, epochs=[]) for c, p in MODES]
    for n in range(EPOCHS[profile]):
        for i, run in enumerate(runs):
            root = work / f"{n}-{i}"
            run["epochs"].append(epoch(root, compiler, bins["hybridserver"], run["clients"], run["period_ns"]))
    for run in runs:
        run["metrics"] = metrics(run["epochs"], run["clients"], run["period_ns"])
    return dict(profile=profile, heap_limit_bytes=8 * 1024**2, runs=runs)


def render(data, profile):
    if (profile not in EPOCHS or data["profile"] != profile or data["heap_limit_bytes"] != 8 * 1024**2
            or len(data["runs"]) != len(MODES)):
        raise ValueError("wrong Hybrid stress profile")
    lines = ["### Hybrid TCP inserts and saturation", "",
             "| Clients | Rows/s | p50 ms | p95 ms | p99 ms | p99.9 ms | Max ms | ≥6 ms | Rows/commit | Targets |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |"]
    queues = ["| Clients | Peak due and outstanding | Max send lag ms | Peak sampled TCP outq B | Peak RSS MiB |",
              "| --- | ---: | ---: | ---: | ---: |"]
    for run, (count, period) in zip(data["runs"], MODES, strict=True):
        if run["clients"] != count or run["period_ns"] != period or len(run["epochs"]) != EPOCHS[profile]:
            raise ValueError("unexpected Hybrid stress workload")
        m = metrics(run["epochs"], count, period)
        if m != run["metrics"]:
            raise ValueError("Hybrid stress metrics differ from observed samples")
        lat = m["latency"]
        target = "Met" if lat["p50_ns"] < 1_500_000 and lat["p99_ns"] < 6_000_000 else "Missed"
        label = str(count) if period else f"{count} burst"
        values = " | ".join(f"{lat[k + '_ns'] / 1e6:.3f}" for k in ("p50", "p95", "p99", "p999", "max"))
        lines.append(f"| {label} | {m['replies_per_second']:.0f} | {values} | {m['late_6ms']} | "
                     f"{m['group_commit_avg_batch_size']:.2f} | {target} |")
        queues.append(f"| {label} | {m['max_due_pending']} | {m['max_send_lag_ns']/1e6:.3f} | "
                      f"{m['max_client_outq_bytes']} | {m['peak_rss_kib']/1024:.2f} |")
    lines.extend(["", *queues, "",
                  f"Independent 256-insert stores per mode · {EPOCHS[profile]}. Each connection schedules "
                  "one 1,500-column insert every 4 ms. The burst schedules all 256 immediately. Latency starts "
                  "at the scheduled time and ends at the full durable reply. Targets are p50 < 1.5 ms and "
                  "p99 < 6 ms. Rates include drain time and exclude setup and shutdown.",
                  "", "Every scheduled reply must arrive and both files must match. After timing, one extra insert must "
                  "close only its peer and another peer must retry successfully. Due and outstanding includes "
                  "driver lag. TCP outq samples each client socket after a complete send. Server RSS includes "
                  "memory outside the 8 MiB Crank heap limit. These short append-only runs reach the tail limit. "
                  "They cannot establish sustained update throughput, linear scaling or steady memory use."])
    return "\n".join(lines)
