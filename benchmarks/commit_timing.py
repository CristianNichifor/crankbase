# SPDX-License-Identifier: Apache-2.0
"""Match instrumented Hybrid commit stages to scheduled TCP requests."""

from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from latency import describe
import sustained


WAVES = {"chunk": 64, "smoke": 6}
ORDERS = (("control", "probe"), ("probe", "control"))
GROUP = ("prepare_ns", "wal_write_ns", "fsync_ns", "publish_ns")
STAGES = ("queue_wait_ns", *GROUP)
FIELDS = ("sequence", "high", *STAGES, "total_ns")


def parse(raw, count):
    lines = raw.splitlines(keepends=True)
    if len(lines) != count * len(FIELDS):
        raise ValueError("incomplete commit trace")
    values = []
    for line in lines:
        if not (2 <= len(line) <= 21 and line.endswith(b"\n") and line[:-1].isdigit() and line[0] != 48):
            raise ValueError("expected positive decimal trace field")
        values.append(int(line))
    return [dict(zip(FIELDS, values[i:i + len(FIELDS)], strict=True))
            for i in range(0, len(values), len(FIELDS))]


def validate_trace(probe):
    # sustained.metrics has already checked the complete assignment, client
    # schedules, group boundaries, response digests and durable file contents.
    samples = sorted(probe["samples"], key=lambda s: s["sequence"])
    trace = probe["trace"]
    digest = sha256()
    previous = None
    earliest = 0
    for sequence, (entry, sample) in enumerate(zip(trace, samples, strict=True), 1):
        if set(entry) != set(FIELDS) or any(type(v) is not int or v <= 0 for v in entry.values()):
            raise ValueError("invalid commit trace fields")
        if entry["sequence"] != sequence or entry["high"] != sample["high"]:
            raise ValueError("commit trace differs from TCP acknowledgement")
        if sum(entry[key] for key in STAGES) != entry["total_ns"]:
            raise ValueError("inconsistent commit duration")
        # A group's publication finishes once, after each member's send and
        # before any of its replies. Consecutive groups cannot overlap.
        if previous is None or sequence > previous["high"]:
            earliest += entry["total_ns"]
            deadline = sample["end_ns"]
        elif (entry["queue_wait_ns"] > previous["queue_wait_ns"]
              or any(entry[k] != previous[k] for k in GROUP)):
            raise ValueError("inconsistent timing within a durable group")
        earliest = max(earliest, sample["send_ns"] + entry["total_ns"])
        deadline = min(deadline, sample["end_ns"])
        if earliest > deadline:
            raise ValueError("server stages do not fit client windows")
        previous = entry
        for key in FIELDS:
            digest.update(f"{entry[key]}\n".encode("ascii"))
    if digest.hexdigest() != probe["trace_sha256"]:
        raise ValueError("commit trace digest mismatch")


def collect(work, compiler, bins, profile):
    waves = WAVES[profile]
    trials = []
    for clients in sustained.CLIENTS:
        pairs = []
        for order in ORDERS:
            pair = dict(clients=clients, order=list(order))
            for variant in order:
                with TemporaryDirectory(dir=work) as directory:
                    root = Path(directory)
                    if variant == "control":
                        run = sustained.trial(root, compiler, bins, clients, waves)
                    else:
                        path = root / "trace"
                        with path.open("xb") as sink:
                            run = sustained.trial(root, compiler, dict(bins, updates=bins["probe"]),
                                                  clients, waves, stdout=sink)
                        raw = path.read_bytes()
                        run["trace"] = parse(raw, clients * waves)
                        run["trace_sha256"] = sha256(raw).hexdigest()
                        validate_trace(run)
                    pair[variant] = run
            pairs.append(pair)
        trials.append(dict(pairs=pairs, metrics=pair_metrics(pairs, clients, waves)))
    return dict(profile=profile, waves=waves, period_ns=sustained.PERIOD, trials=trials)


def pair_metrics(pairs, clients, waves):
    elapsed = {"control": [], "probe": []}
    sizes = {"control": [], "probe": []}
    records = []
    lag = 0
    for pair, order in zip(pairs, ORDERS, strict=True):
        if pair["order"] != list(order) or pair["clients"] != clients:
            raise ValueError("unexpected commit probe order")
        for variant in order:
            run = pair[variant]
            metrics = sustained.metrics(run, clients, waves)
            if metrics != run["metrics"]:
                raise ValueError("commit trial metrics differ from observations")
            sizes[variant].extend(metrics["group_sizes"])
            elapsed[variant].extend(s["end_ns"] - s["due_ns"] for s in run["samples"])
        probe = pair["probe"]
        validate_trace(probe)
        records.extend(probe["trace"])
        lag += sum(s["send_ns"] - s["due_ns"] for s in probe["samples"])

    # Count shared file operations once for percentiles and once per
    # waiting request for shares of aggregate scheduled latency.
    commits = [entry for entry in records if entry["sequence"] == entry["high"]]
    total = sum(elapsed["probe"])
    shares = {k: sum(row[k] for row in records) for k in STAGES}
    shares["driver_ns"] = lag
    shares["outside_ns"] = total - lag - sum(row["total_ns"] for row in records)
    stages = {"queue_wait_ns": describe([entry["queue_wait_ns"] for entry in records])}
    stages.update({key: describe([entry[key] for entry in commits]) for key in GROUP})
    return dict(elapsed={k: describe(v) for k, v in elapsed.items()}, stages=stages,
                batch={k: sum(v) / len(v) for k, v in sizes.items()}, commits=len(commits),
                requests=len(records), shares=shares, total_ns=total)


def render(data, profile):
    waves = WAVES[profile]
    if (data["profile"] != profile or data["waves"] != waves or data["period_ns"] != sustained.PERIOD
            or len(data["trials"]) != len(sustained.CLIENTS)):
        raise ValueError("unexpected commit probe workload")
    lines = ["### Hybrid commit timing", "",
             "| Peers | Writes per build | Control p50 / p99 ms | Probe p50 / p99 ms | Control / probe writes per commit |",
             "| ---: | ---: | ---: | ---: | ---: |"]
    table = ["| Peers | Interval | Samples | p50 µs | p95 µs | p99 µs | Share of scheduled latency |",
             "| ---: | --- | ---: | ---: | ---: | ---: | ---: |"]
    for trial, clients in zip(data["trials"], sustained.CLIENTS, strict=True):
        result = pair_metrics(trial["pairs"], clients, waves)
        if trial["metrics"] != result:
            raise ValueError("commit probe stage metrics differ from raw timing")
        latency = result["elapsed"]
        times = [f"{latency[v]['p50_ns']/1e6:.3f} / {latency[v]['p99_ns']/1e6:.3f}" for v in ORDERS[0]]
        lines.append(f"| {clients} | {result['requests']:,} | {times[0]} | {times[1]} | "
                     f"{result['batch']['control']:.2f} / {result['batch']['probe']:.2f} |")
        for key in ("driver_ns", *STAGES, "outside_ns"):
            share = result["shares"][key] * 100 / result["total_ns"]
            count = result["commits"] if key in GROUP else result["requests"]
            dist = result["stages"].get(key)
            values = " | ".join(f"{dist[p]/1000:.1f}" for p in ("p50_ns", "p95_ns", "p99_ns")) if dist else "— | — | —"
            table.append(f"| {clients} | `{key}` | {count:,} | {values} | {share:.1f}% |")
    lines.extend(["", f"Two pairs per client count, reversing order. Each build runs {waves} waves per pair "
                  "on a fresh store, one update per peer every 10 ms. Percentiles use scheduled arrivals. "
                  "Probe instrumentation can change grouping and timing.", "", *table, "",
                  "The probe counts queue wait from receipt of the complete request through staging until "
                  "publication starts. This excludes polling and socket backlog. Prepare includes hashing, WAL open and size checks. "
                  "Fsync covers the WAL sync alone. Publish includes file close, manifest replacement and "
                  "directory sync.", "",
                  "Queue percentiles count requests. Shared stage percentiles count commits. Shares weight "
                  "each stage by the requests waiting for it and divide by summed scheduled-to-reply time. "
                  "Driver measures delay before send. Outside includes transport, scheduling, unread requests "
                  "and reply delivery. Percentiles cannot be added."])
    return "\n".join(lines)
