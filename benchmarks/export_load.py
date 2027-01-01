# SPDX-License-Identifier: Apache-2.0
"""Matched, instrumented exports from the same immutable CBJ2 journal."""

from contextlib import ExitStack
from hashlib import sha256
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
    "sync4_generation": ("96 MiB/s + 4 MiB sync", 4 << 20),
    "sync8_generation": ("96 MiB/s + 8 MiB sync", 8 << 20),
}


def trial(root, parent, compiler, bins, seed, plan, mode):
    store = root / "store"
    store.mkdir()
    os.link(parent, store / "j0000000000000001")
    (store / "ACTIVE").write_bytes(seed)
    (store / "j0000000000000002").touch()
    children = []
    with (root / "writer").open("xb") as writer, (root / "worker").open("xb") as worker, \
            serve(compiler, bins["online_io"], root, places=g.CLIENTS, stderr=writer,
                  stdout=subprocess.DEVNULL, on_start=children.append) as (first, _), ExitStack() as stack:
        first.settimeout(180)
        first.sendall(sustained.packet(0, g.SPAN // g.CLIENTS))
        warm = list(receive(first))
        peers = stress.connections(first, stack, g.CLIENTS)
        pid = children[0].pid
        masks = latency.writer_masks(pid)
        with g.process(root, bins[mode + "_io"], plan["worker"], stderr=worker) as bg:
            affinity = sorted(os.sched_getaffinity(bg.pid))
            run = g.drive(peers, pid, g.SPAN)
            answer, _ = bg.communicate(timeout=240)
            require(bg.returncode == 0 and answer == b"1\n", "diagnostic export failed")
    traces = [generation_io.parse((root / name).read_bytes()) for name in ("writer", "worker")]
    with serve(compiler, bins["online"], root, places=1, stdout=subprocess.DEVNULL) as (peer, _):
        reopened = g.live(peer, g.SPAN * 2)
    return dict(mode=mode, run=run, masks=masks, worker=affinity, warm=warm, traces=traces,
                files=journal_load.files(store), seals=g.seals(store, 2, run), reopened=reopened)


def collect(work, compiler, bins, seed, plan):
    trials = []
    for mode in MODES:
        with TemporaryDirectory(dir=work) as folder:
            trials.append(trial(Path(folder), work / "parent", compiler, bins, seed, plan, mode))
    return dict(seed=stress.digest(seed), trials=trials)


def schedule(run, base):
    return stress.verify_schedule(run, g.CLIENTS, sustained.PERIOD, g.SPAN,
                                  len(sustained.sample_points(g.SPAN)), sustained.DRAIN, base=base)


def verify_store(item, parent, initial):
    records, groups = schedule(item["run"], g.SPAN)
    size, seal = g.metadata(item["seals"], groups, 2)
    raw = bytes.fromhex(item["seals"])
    journal = sha256()
    start = 0
    for i, count in enumerate(groups):
        journal.update(raw[i*44:i*44+24])
        for pos in range(start, start + count):
            slot = records[pos]
            journal.update(sustained.packet(slot % g.CLIENTS, (g.SPAN + slot) // g.CLIENTS + 1,
                                            g.SPAN + pos + 1))
        journal.update(raw[i*44+24:(i+1)*44])
        start += count
    files = {name: parent["files"][name] for name in ("s0000000000000001", "c0000000000000001",
                                                      "m0000000000000001")}
    files["ACTIVE"] = g.fingerprint([0x31474243, 1, g.SPAN, 3, initial[0], size, *([0]*14),
                                     initial[1], seal, *([0]*14)])
    files["j0000000000000002"] = journal.hexdigest()
    files["j0000000000000003"] = stress.digest(b"")
    require(files == item["files"], "diagnostic export or successor differs")
    latest = item["run"]["samples"][-g.CLIENTS:]
    frames = [sustained.packet(k, 2 * g.SPAN // g.CLIENTS, s["sequence"]) for k, s in enumerate(latest)]
    require(item["reopened"] == stress.digest(b"".join(frames)), "wrong reopened diagnostic view")


def render(data, parent, plan):
    first = parent["runs"][0]
    initial = g.metadata(parent["seals"][0], schedule(first, 0)[1], 1)
    seed = g.fingerprint([0x31474243, 1, g.SPAN, 2, initial[0], *([0]*15), initial[1], *([0]*15)])
    require(data["seed"] == seed and [t["mode"] for t in data["trials"]] == list(MODES),
            "different input or missing export trial")
    lines = ["### Background export and foreground writes", "",
             "Four instrumented exports in fixed order with the same sealed input and offered schedule. "
             "I/O overlap alone cannot establish the cause of a delay.", "",
             "| PAX export policy | Client p50 ms | Client p99 ms | Peak writer MiB |",
             "| --- | ---: | ---: | ---: |"]
    details = []
    for item in data["trials"]:
        label, interval = MODES[item["mode"]]
        latency.check_masks(item["masks"], plan)
        require(item["worker"] == [plan["worker"]] and
                item["warm"] == [first["samples"][-g.CLIENTS]["sequence"], g.SPAN],
                "unexpected exporter affinity or warmup retry")
        verify_store(item, parent, initial)
        run = item["run"]
        stats = latency.describe([s["end_ns"] - s["due_ns"] for s in run["samples"]])
        peak = max(m["peak_kib"] for m in run["memory"])
        lines.append(f"| {label} | {stats['p50_ns']/1e6:.3f} | {stats['p99_ns']/1e6:.3f} | {peak/1024:.2f} |")
        metrics = generation_io.analyze(*item["traces"], run, interval_bytes=interval)
        if item["mode"] != "export_generation":
            require(metrics["export_ns"] * 96 * 2**20 >= g.SPAN * 12000 * 10**9,
                    "paced export faster than payload budget")
        details.append(generation_io.render(metrics, label=label))
    return "\n".join(lines) + "\n\n" + "\n\n".join(details)
