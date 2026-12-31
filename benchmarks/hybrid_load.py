# SPDX-License-Identifier: Apache-2.0
"""Race wide TCP appends and full-prefix reads with bounded checkpoint publication."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import struct
import subprocess
from time import perf_counter_ns, sleep

from latency import describe, worker_command
from resident import serve
from test_hybrid import manifest
from test_store import checksum

WIDTH = 1500
WAVES = 128
INTERVAL = 4
PERIOD_NS = 10_000_000
ROW = struct.Struct(f"<{WIDTH}Q")


def fixture():
    # The row and column coordinates must both affect the expected output.
    values = [tuple((17 * i + 31 * col + 7) % 1024 for col in range(WIDTH)) for i in range(WAVES + 1)]
    packets = []
    digest = sha256()
    prefixes = {}
    for number, row in enumerate(values, 1):
        payload = ROW.pack(*row)
        packets.append(struct.pack("<4sHHIQ", b"CBH1", WIDTH, 0, 1, number) + payload)
        digest.update(payload)
        prefixes[number] = digest.hexdigest()
    return values, packets, prefixes


def record(data):
    return {"bytes": len(data), "sha256": sha256(data).hexdigest()}


def model(values, packets, rows):
    log = b"".join(packets[:rows])
    head = manifest(log, WIDTH, rows, rows)
    columns = b"".join(struct.pack(f"<{rows}Q", *col) for col in zip(*values[:rows], strict=True))
    body = struct.pack("<QQ", 0x31504348, 1) + head + columns
    return record(body + struct.pack("<Q", checksum(body)))


def trial(root, compiler, bins, packets, enabled):
    folder = root / "store"
    folder.mkdir(parents=True)
    commands = {key: worker_command(bins[key]) for key in ("hotreader", "checkpoint", "restore")}
    origin = perf_counter_ns()

    def append(packet):
        start = perf_counter_ns() - origin
        peer.sendall(packet)
        reply = bytearray()
        while len(reply) < 8:
            part = peer.recv(8 - len(reply))
            if not part:
                raise EOFError("short Hybrid TCP acknowledgement")
            reply.extend(part)
        return dict(start_ns=start, end_ns=perf_counter_ns() - origin, rows=struct.unpack("<Q", reply)[0])

    def invoke(name):
        start = perf_counter_ns() - origin
        output = subprocess.check_output(commands[name], cwd=folder, timeout=30)
        sample = dict(start_ns=start, end_ns=perf_counter_ns() - origin)
        if name == "checkpoint":
            sample["rows"] = int(output)
            if output != f"{sample['rows']}\n".encode():
                raise ValueError("unexpected checkpoint reply")
        else:
            sample["rows"] = len(output) // ROW.size
            sample["sha256"] = sha256(output).hexdigest()
        return sample

    def stream(name):
        # Each stream queues independently. A slow checkpoint must never
        # delay the next client request by a direct wait in this driver.
        stride = INTERVAL if name == "checkpoint" else 1
        samples = []
        for number in range(stride, WAVES + 1, stride):
            due = initial["end_ns"] + number * PERIOD_NS
            remaining = origin + due - perf_counter_ns()
            if remaining > 0:
                sleep(remaining / 1e9)
            sample = append(packets[number]) if name == "write" else invoke(name)
            samples.append(dict(sample, due_ns=due))
        return samples

    with serve(compiler, bins["hybridserver"], root) as (peer, _), ThreadPoolExecutor(2) as pool:
        initial = append(packets[0])
        read = pool.submit(stream, "hotreader")
        if enabled:
            checkpoints = pool.submit(stream, "checkpoint")
        writes = stream("write")
        data = dict(initial=initial, write=writes, read=read.result(),
                    snapshots=checkpoints.result() if enabled else [])
    data["store"] = {key: record((folder / key).read_bytes()) for key in ("HYBRID.WAL", "HYBRID.MANIFEST")}
    if enabled:
        data["checkpoint"] = record((folder / "HYBRID.CHECKPOINT").read_bytes())
        output = subprocess.check_output(commands["restore"], cwd=folder, timeout=30)
        data["restore"] = record(output)
    data["latency"] = distributions(data)
    return data


def distributions(data):
    result = {}
    for key in ("write", "read"):
        samples = data[key]
        result[key] = {"arrival": describe([s["end_ns"] - s["due_ns"] for s in samples]),
                       "dispatch": describe([s["end_ns"] - s["start_ns"] for s in samples])}
    return result


def collect(work, compiler, bins):
    _, packets, _ = fixture()
    return {name: trial(work / name, compiler, bins, packets, name == "background")
            for name in ("control", "background")}


def check_time(sample, after):
    start, end = sample["start_ns"], sample["end_ns"]
    if (type(start) is not int or type(end) is not int or not after <= start < end
            or type(sample["rows"]) is not int):
        raise ValueError("invalid Hybrid sample or overlapping requests in a stream")


def overlaps(a, b):
    return a["start_ns"] < b["end_ns"] and b["start_ns"] < a["end_ns"]


def validate(data, enabled, prefixes):
    initial = data["initial"]
    check_time(initial, 0)
    if initial["rows"] != 1:
        raise ValueError("unexpected initial acknowledgement")
    for path in ("write", "read", "snapshots"):
        stride = INTERVAL if path == "snapshots" else 1
        count = 0 if path == "snapshots" and not enabled else WAVES // stride
        if len(data[path]) != count:
            raise ValueError("incomplete Hybrid schedule")
        after = initial["end_ns"]
        for index, sample in enumerate(data[path], 1):
            due = initial["end_ns"] + index * stride * PERIOD_NS
            if type(sample["due_ns"]) is not int or sample["due_ns"] != due:
                raise ValueError("unexpected Hybrid arrival")
            check_time(sample, max(after, due))
            after = sample["end_ns"]
            if path == "write" and sample["rows"] != index + 1:
                raise ValueError("incorrect Hybrid acknowledgement")

    # The reader or checkpoint can pin any head between the most recent
    # completed append at launch and the last request sent before exit.
    observed = data["read"] + data["snapshots"]
    for sample in observed:
        low = 1 + sum(w["end_ns"] <= sample["start_ns"] for w in data["write"])
        high = 1 + sum(w["start_ns"] < sample["end_ns"] for w in data["write"])
        if not low <= sample["rows"] <= high or any(
                p["end_ns"] <= sample["start_ns"] and p["rows"] > sample["rows"] for p in observed):
            raise ValueError("impossible Hybrid snapshot")
    if any(read["sha256"] != prefixes[read["rows"]] for read in data["read"]):
        raise ValueError("Hybrid reader returned incorrect data")
    computed = distributions(data)
    if data["latency"] != computed:
        raise ValueError("Hybrid latency does not match raw intervals")
    counts = {key: sum(any(overlaps(s, c) for c in data["snapshots"]) for s in data[key])
              for key in ("write", "read")}
    return computed, counts


def render(data):
    values, packets, prefixes = fixture()
    log = b"".join(packets)
    expected = {"HYBRID.WAL": record(log),
                "HYBRID.MANIFEST": record(manifest(log, WIDTH, WAVES + 1, WAVES + 1))}
    lines = ["## Hybrid · partial checkpoints under load", "",
             "| Run | Operation | Samples | Arrival p50 ms | p95 ms | p99 ms | p99.9 / max ms | "
             "Dispatch p50 ms | Dispatch p99 ms | Checkpoint overlaps |",
             "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    baseline = {}
    shifts = []
    for name in ("control", "background"):
        run = data[name]
        if run["store"] != expected:
            raise ValueError("Hybrid files differ from committed rows")
        measured, counts = validate(run, name == "background", prefixes)
        for key, label in (("write", "TCP append"), ("read", "Fresh prefix read")):
            arrival = measured[key]["arrival"]
            percentiles = " | ".join(f"{arrival[p]/1e6:.3f}" for p in ("p50_ns", "p95_ns", "p99_ns", "max_ns"))
            dispatch = measured[key]["dispatch"]
            lines.append(f"| {name} | {label} | {WAVES} | {percentiles} | {dispatch['p50_ns']/1e6:.3f} | "
                         f"{dispatch['p99_ns']/1e6:.3f} | {counts[key]} |")
            if name == "control":
                baseline[key] = arrival["p99_ns"]
            else:
                shift = 100 * (arrival["p99_ns"] / baseline[key] - 1)
                result = "at or above" if 100 * arrival["p99_ns"] >= 115 * baseline[key] else "within"
                conclusion = f"{result} budget" if counts[key] else "no checkpoint overlap observed"
                shifts.append(f"{label} {shift:+.2f}% ({conclusion})")
    background = data["background"]
    rows = background["snapshots"][-1]["rows"]
    if (background["checkpoint"] != model(values, packets, rows)
            or background["restore"] != {"bytes": rows * ROW.size, "sha256": prefixes[rows]}):
        raise ValueError("final Hybrid checkpoint or restore differs from pinned prefix")
    lines += ["", "Arrival p99 change against a +15% interference budget — " + ", ".join(shifts) + ".",
              "", f"One initial row is excluded. Each wave schedules a durable 1,500-column loopback insert "
              f"and a new reader process returning the entire committed prefix. Control runs first. "
              f"The second run schedules a checkpoint every {INTERVAL} waves ({WAVES // INTERVAL} total). "
              f"Arrivals are scheduled every {PERIOD_NS/1e6:g} ms. Each stream queues independently with one request in flight. "
              "Arrival latency includes that delay. Dispatch timing starts at send or process launch. "
              "The reader and checkpoint processes share the worker CPU. "
              f"With {WAVES} samples p99.9 equals the maximum. All waves count. Overlaps count client "
              "intervals intersecting a checkpoint process window, without proving simultaneous disk I/O.",
              "", f"The last checkpoint restored {rows} rows from {background['checkpoint']['bytes']:,} bytes "
              f"versus {80 + 256 * ROW.size:,} bytes for a padded Column segment. The original "
              f"{len(log):,}-byte WAL and 64-byte manifest remain. File lengths exclude filesystem overhead. "
              "One bounded tail cannot establish sustained throughput or stable tail latency."]
    return "\n".join(lines)
