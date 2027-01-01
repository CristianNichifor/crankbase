# SPDX-License-Identifier: Apache-2.0
"""Matched, instrumented exports from the same immutable CBJ2 journal."""

from contextlib import ExitStack
from hashlib import file_digest, sha256
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

import generation_io
import generation_load as g
import journal_load
import latency
from resident import serve
import stress
from summary import require
import sustained
from test_row_server import receive


# Label and periodic sync interval in payload bytes. All paced cases
# retain the final file and publication barriers of the control.
MODES = {
    "export_generation": ("Unpaced", 0),
    "paced_generation": ("96 MiB/s", 0),
    "sync1_generation": ("96 MiB/s + 1 MiB sync", 1 << 20),
    "sync2_generation": ("96 MiB/s + 2 MiB sync", 2 << 20),
    "sync4_generation": ("96 MiB/s + 4 MiB sync", 4 << 20),
    "sync8_generation": ("96 MiB/s + 8 MiB sync", 8 << 20),
}


CONTROL = "writer_only"


def trial_order(number):
    require(type(number) is int and number > 0, "invalid export workflow number")
    modes = list(MODES)
    offset = (number - 1) % len(modes)
    return [CONTROL, *modes[offset:], *modes[:offset]]


def windows(number):
    # The slot still selects a key modulo 64. With fewer peers each
    # socket alternates among multiple keys in a fixed, ordered stream.
    return ([(g.CLIENTS, mode) for mode in trial_order(number)] +
            [(clients, mode) for clients in (16, 32) for mode in (CONTROL, "sync1_generation")])


def trial(root, parent, compiler, bins, seed, plan, clients, mode):
    store = root / "store"
    store.mkdir()
    os.link(parent, store / "j0000000000000001")
    (store / "ACTIVE").write_bytes(seed)
    (store / "j0000000000000002").touch()
    children = []
    with (root / "writer").open("xb") as writer, \
            serve(compiler, bins["online_io"], root, places=clients, stderr=writer,
                  stdout=subprocess.DEVNULL, on_start=children.append) as (first, _), ExitStack() as stack:
        first.settimeout(180)
        first.sendall(sustained.packet(0, g.SPAN // g.CLIENTS))
        warm = list(receive(first))
        peers = stress.connections(first, stack, clients)
        pid = children[0].pid
        masks = latency.writer_masks(pid)
        affinity = []
        if mode == CONTROL:
            run = g.drive(peers, pid, g.SPAN)
        else:
            with (root / "worker").open("xb") as worker, \
                    g.process(root, bins[mode + "_io"], plan["worker"], stderr=worker) as bg:
                affinity = sorted(os.sched_getaffinity(bg.pid))
                run = g.drive(peers, pid, g.SPAN)
                answer, _ = bg.communicate(timeout=240)
                require(bg.returncode == 0 and answer == b"1\n", "diagnostic export failed")
    names = ("writer",) if mode == CONTROL else ("writer", "worker")
    traces = [generation_io.parse((root / name).read_bytes()) for name in names]
    # Restart without instrumentation. Resolve every latest retry and
    # verify the store still consists of exactly the scheduled groups.
    retries = bytearray()
    with serve(compiler, bins["online"], root, places=1, stdout=subprocess.DEVNULL) as (peer, _):
        peer.settimeout(180)
        for key in range(g.CLIENTS):
            peer.sendall(sustained.packet(key, 2 * g.SPAN // g.CLIENTS))
            retries.extend(stress.REPLY.pack(*receive(peer)))
        reopened = g.live(peer, g.SPAN * 2)
    return dict(mode=mode, clients=clients, run=run, masks=masks, worker=affinity, warm=warm,
                traces=traces, retries=retries.hex(), files=journal_load.files(store),
                seals=g.seals(store, 2, run, clients=clients), reopened=reopened)


def collect(work, compiler, bins, seed, plan):
    trials = []
    number = int(os.environ.get("GITHUB_RUN_NUMBER", "1"))
    with (work / "parent").open("rb") as source:
        parent_sha256 = file_digest(source, "sha256").hexdigest()
    for clients, mode in windows(number):
        with TemporaryDirectory(dir=work) as folder:
            trials.append(trial(Path(folder), work / "parent", compiler, bins, seed, plan, clients, mode))
    return dict(seed=stress.digest(seed), parent_sha256=parent_sha256,
                workflow_number=number, trials=trials)


def schedule(run, base, clients=g.CLIENTS):
    return stress.verify_schedule(run, clients, sustained.PERIOD, g.SPAN,
                                  len(sustained.sample_points(g.SPAN)), sustained.DRAIN, base=base)


def journal_digest(records, groups, seals, base):
    raw = bytes.fromhex(seals)
    journal = sha256()
    start = 0
    for i, count in enumerate(groups):
        journal.update(raw[i*44:i*44+24])
        for pos in range(start, start + count):
            slot = records[pos]
            journal.update(sustained.packet(slot % g.CLIENTS, (base + slot) // g.CLIENTS + 1,
                                            base + pos + 1))
        journal.update(raw[i*44+24:(i+1)*44])
        start += count
    return journal.hexdigest()


def verify_store(item, parent, initial, *, control_hash=None, clients=g.CLIENTS):
    records, groups = schedule(item["run"], g.SPAN, clients)
    size, seal = g.metadata(item["seals"], groups, 2)
    if control_hash is None:
        files = {name: parent["files"][name] for name in ("s0000000000000001", "c0000000000000001",
                                                          "m0000000000000001")}
    else:
        files = {"j0000000000000001": control_hash}
    files["ACTIVE"] = g.fingerprint([0x31474243, 1, g.SPAN, 3, initial[0], size, *([0]*14),
                                     initial[1], seal, *([0]*14)])
    files["j0000000000000002"] = journal_digest(records, groups, item["seals"], g.SPAN)
    files["j0000000000000003"] = stress.digest(b"")
    require(files == item["files"], "diagnostic export or successor differs")
    latest = item["run"]["samples"][-g.CLIENTS:]
    frames = [sustained.packet(k, 2 * g.SPAN // g.CLIENTS, s["sequence"]) for k, s in enumerate(latest)]
    require(item["reopened"] == stress.digest(b"".join(frames)), "wrong reopened diagnostic view")


def targets(p99, baseline):
    absolute = "Met" if p99 < 15_000_000 else "Missed"
    if baseline is None:
        return f"— | {absolute} | —"
    change = (p99 - baseline) * 100 / baseline
    relative = "Met" if p99 * 100 < baseline * 115 else "Missed"
    return f"{change:+.2f}% | {absolute} | {relative}"


def check_order(data):
    order = windows(data["workflow_number"])
    require(all(type(t["clients"]) is int for t in data["trials"]) and
            [(t["clients"], t["mode"]) for t in data["trials"]] == order,
            "different clients, export order or missing trial")
    previous = 0
    for item in data["trials"]:
        require(len(item["traces"]) == (1 if item["mode"] == CONTROL else 2),
                "unexpected export trace count")
        writer = item["traces"][0]
        run = item["run"]
        require(type(run["start_ns"]) is int and previous <= writer["start_ns"] <= run["start_ns"]
                and run["start_ns"] + max(s["end_ns"] for s in run["samples"]) <= writer["end_ns"],
                "writer trial order or lifetime differs")
        previous = writer["end_ns"]


def render(data, parent, plan):
    first = parent["runs"][0]
    records, groups = schedule(first, 0)
    initial = g.metadata(parent["seals"][0], groups, 1)
    seed = g.fingerprint([0x31474243, 1, g.SPAN, 2, initial[0], *([0]*15), initial[1], *([0]*15)])
    require(data["seed"] == seed and data["parent_sha256"] ==
            journal_digest(records, groups, parent["seals"][0], 0), "different sealed input")
    check_order(data)
    lines = ["### Background export and foreground writes", "",
             "Each client count starts with a writer-only control. All stores start with the same sealed "
             f"journal. Each socket offers 100 writes/s. Each trial covers {g.SPAN:,} writes over 64 keys. "
             "All 64 latest retries matched after restart. "
             "Both targets use unrounded client p99 over the full scheduled trial. "
             "A single run cannot isolate cache, scheduler or host effects.", "",
             "| Clients | PAX export policy | Client p50 ms | Client p99 ms | p99 vs same clients | <15 ms | <15% increase | Peak writer MiB |",
             "| ---: | --- | ---: | ---: | ---: | --- | --- | ---: |"]
    details = []
    baseline = None
    for item in data["trials"]:
        clients = item["clients"]
        control = item["mode"] == CONTROL
        if control:
            baseline = None
        label, interval = ("Writer only", 0) if control else MODES[item["mode"]]
        latency.check_masks(item["masks"], plan)
        require(item["worker"] == ([] if control else [plan["worker"]]) and
                item["warm"] == [first["samples"][-g.CLIENTS]["sequence"], g.SPAN],
                "unexpected exporter affinity or warmup retry")
        verify_store(item, parent, initial, clients=clients,
                     control_hash=data["parent_sha256"] if control else None)
        run = item["run"]
        replies = b"".join(stress.REPLY.pack(s["sequence"], 2 * g.SPAN)
                           for s in run["samples"][-g.CLIENTS:])
        require(item["retries"] == replies.hex(), "latest retry differs after restart")
        stats = latency.describe([s["end_ns"] - s["due_ns"] for s in run["samples"]])
        peak = max(m["peak_kib"] for m in run["memory"])
        lines.append(f"| {clients} | {label} | {stats['p50_ns']/1e6:.3f} | {stats['p99_ns']/1e6:.3f} | "
                     f"{targets(stats['p99_ns'], baseline)} | {peak/1024:.2f} |")
        if control:
            writer = generation_io.validate(item["traces"][0])
            wal, _ = generation_io.split_writer(writer, run)
            syncs = generation_io.stats([r for r in wal if r[-1] == generation_io.APPEND])
            details.append(f"**{clients} clients** · Writer only recorded {syncs['calls']:,} journal syncs. "
                           f"The longest took {syncs['max_ns']/1e6:.3f} ms.")
            baseline = stats["p99_ns"]
            continue
        metrics = generation_io.analyze(*item["traces"], run, interval_bytes=interval)
        if item["mode"] != "export_generation":
            require(metrics["export_ns"] * 96 * 2**20 >= g.SPAN * 12000 * 10**9,
                    "paced export faster than payload budget")
        details.append(generation_io.render(metrics, label=f"{clients} clients · {label}"))
    return "\n".join(lines) + "\n\n" + "\n\n".join(details)
