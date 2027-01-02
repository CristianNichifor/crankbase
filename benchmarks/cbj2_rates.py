# SPDX-License-Identifier: Apache-2.0
"""Open-loop CBJ2 rate sweep and paired arrival control for hosted Linux runs."""

import argparse
import hashlib
from bisect import bisect_right
from itertools import pairwise
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from time import perf_counter_ns

import cadence
from column import revision
import journal_load as journal
import latency
from mvp import host
from resident import serve
import stalls
from stress import REPLY
import sustained
from test_journal import reply
from test_row_server import receive
from summary import require

PERIODS = (40_000_000, 20_000_000, 10_000_000, 5_000_000)
WAVES = 8
PAIR_WAVES = 64
PAIR_PERIOD = 10_000_000
ARRIVALS = ("burst", "staggered", "staggered", "burst")
SYNC_ORDER = ("full", "data", "data", "full")
SYNC_WAVES = 8


def schedule():
    return PERIODS + PERIODS[::-1]


def diagnostics(observation, period):
    samples = observation["samples"]
    split = cadence.split([observation], journal.PEERS)
    backlog = stalls.backlog(samples)
    lag = sorted(s["send_ns"] - s["due_ns"] for s in samples)
    # Due but unsubmitted work can increase only at scheduled arrivals.
    # Include partial sends until the last byte entered the local TCP stack.
    submitted = sorted(s["submitted_ns"] for s in samples)
    pending = max(i + 1 - bisect_right(submitted, s["due_ns"]) for i, s in enumerate(samples))
    deadline = observation["waves"] * period
    starts = sorted(s["send_ns"] for s in samples)
    gaps = sorted(b-a for a, b in pairwise(starts))
    return dict(
        offered_per_s=journal.PEERS * 1_000_000_000 // period,
        send_lag_p99_ns=lag[(len(lag) * 99 - 1) // 100],
        send_gap_p50_ns=gaps[(len(gaps)-1)//2], send_gap_p99_ns=gaps[(len(gaps)*99-1)//100],
        split=split, backlog=backlog, peak_due_unsubmitted=pending,
        submitted_before_deadline=bisect_right(submitted, deadline),
        replies_before_deadline=sum(s["end_ns"] <= deadline for s in samples),
        submitted_to_reply=latency.describe([s["end_ns"] - s["submitted_ns"] for s in samples]),
    )


def placement(plan):
    latency.describe_placement(plan)
    client, server = plan["client"], plan["server"]
    require(server != client, "CBJ2 sweep requires distinct driver and server CPUs")
    siblings = [plan["siblings"][str(cpu)] for cpu in (server, client)]
    if "unknown" in siblings:
        topology = "physical core separation unknown"
    elif siblings[0] == siblings[1]:
        topology = "shared physical core reported"
    else:
        topology = "distinct physical cores reported"
    return f"Server CPU {server}, driver CPU {client}, {topology}."


def sync_trial(root, compiler, bins, mode):
    # Exactly one request in flight makes LSN assignment and group
    # boundaries deterministic, even if the barrier changes batch timing.
    folder = root / "store"
    folder.mkdir()
    other = "data" if mode == "full" else "full"
    peers = journal.PEERS
    total = (SYNC_WAVES + 1) * peers
    children = []
    replies = bytearray()
    samples = []
    with serve(compiler, bins[mode], root, places=1, on_start=children.append) as (peer, _):
        masks = latency.writer_masks(children[0].pid)
        for i in range(total):
            frame = sustained.packet(i % peers, 1 + i // peers)
            start = perf_counter_ns()
            peer.sendall(frame)
            sequence, high = receive(peer)
            elapsed = perf_counter_ns() - start
            require(sequence == high == i + 1, "unexpected CBJ2 singleton acknowledgement")
            replies.extend(REPLY.pack(sequence, high))
            if i >= peers:
                samples.append(elapsed)
    before = journal.files(folder)
    recovery = subprocess.check_output(latency.worker_command(bins["recover64"]), cwd=folder, timeout=60)
    with serve(compiler, bins[other], root, places=1) as (peer, _):
        for key in range(peers):
            peer.sendall(sustained.packet(key, SYNC_WAVES + 1))
            replies.extend(REPLY.pack(*receive(peer)))
    return dict(mode=mode, restart=other, cpu_masks=masks, before=before, after=journal.files(folder),
                recovery=recovery.decode("ascii"), replies_sha256=hashlib.sha256(replies).hexdigest(),
                roundtrip_ns=samples, latency=latency.describe(samples))


def sync_control(data):
    peers = journal.PEERS
    total = (SYNC_WAVES + 1) * peers
    size = total * (sustained.FRAME_BYTES + 44)
    expected, _ = journal.journal_hash(range(total), [1] * total)
    replies = b"".join(REPLY.pack(i, i) for i in range(1, total + 1))
    replies += b"".join(REPLY.pack(i, total) for i in range(total - peers + 1, total + 1))
    binaries = data["writer_sha256"]
    require(set(binaries) == {"full", "data"} and binaries["full"] != binaries["data"]
            and all(len(digest) == 64 and bytes.fromhex(digest).hex() == digest for digest in binaries.values()),
            "expected distinct full and data writer binaries")
    lines = ["### CBJ2 append sync policies with identical journal bytes", "",
             f"One loopback connection · {peers} setup inserts · {total - peers} measured updates per run · "
             f"{size:,} bytes in each journal.", "",
             "| Append policy | p50 ms | p95 ms | p99 ms | Max ms | Restart policy |",
             "| --- | ---: | ---: | ---: | ---: | --- |"]
    for run, mode in zip(data["sync_runs"], SYNC_ORDER, strict=True):
        other = "data" if mode == "full" else "full"
        require(run["mode"] == mode and run["restart"] == other, "unexpected CBJ2 sync policy order")
        latency.check_masks(run["cpu_masks"], data["placement"])
        require(run["before"] == {"JOURNAL": expected} == run["after"], "CBJ2 sync journal mismatch")
        require(run["recovery"] == reply(total, total, size).decode()
                and run["replies_sha256"] == hashlib.sha256(replies).hexdigest(), "CBJ2 recovery or retry mismatch")
        samples = run["roundtrip_ns"]
        require(len(samples) == total - peers and latency.describe(samples) == run["latency"],
                "CBJ2 sync latency mismatch")
        times = " | ".join(f"{run['latency'][k + '_ns']/1e6:.3f}" for k in ("p50", "p95", "p99", "max"))
        lines.append(f"| {mode} | {times} | {other} |")
    lines += ["", f"All four journals matched the reconstructed SHA-256 `{expected}` before and after "
              "restart and latest-version retries. Each closed-loop sample spans send through ACK for "
              "one commit, including TCP and scheduling. Data requests fdatasync with full sync fallback. "
              "Release runs measure policy latency. Separate fault tests trace the calls."]
    return "\n".join(lines)


def collect(compiler, build):
    plan = latency.placement()
    placement(plan)
    bins = {name: build / name / "program" for name in ("journal_server", "recover64")}

    writers = dict(full=bins["journal_server"], data=build / "journal_data/program")
    hashes = {name: hashlib.sha256(binary.read_bytes()).hexdigest() for name, binary in writers.items()}

    def trial(period, waves, arrival):
        with TemporaryDirectory(dir=build) as work:
            run = journal.measure(Path(work), compiler, bins, "CBJ2", waves, period=period,
                                  staggered=arrival == "staggered")
        run.update(period_ns=period, diagnostics=diagnostics(run["observation"], period))
        return run

    with latency.pinned(plan):
        runs = [trial(period, WAVES, "burst") for period in schedule()]
        pairs = [dict(trial(PAIR_PERIOD, PAIR_WAVES, arrival), arrival=arrival) for arrival in ARRIVALS]
        sync_runs = []
        for mode in SYNC_ORDER:
            with TemporaryDirectory(dir=build) as work:
                sync_runs.append(sync_trial(Path(work), compiler, {**bins, **writers}, mode))
    return dict(schema=3, runs=runs, pairs=pairs, sync_runs=sync_runs, writer_sha256=hashes,
                placement=plan, host=host(build), compiler=revision(compiler),
                engine=revision(Path(__file__).resolve().parents[1]))


def verified(run, period, waves, plan, *, staggered=False):
    require(type(run["period_ns"]) is int and run["period_ns"] == period, "unexpected CBJ2 rate order")
    metrics = journal.verify(run, "CBJ2", waves, plan, period=period, staggered=staggered)
    diag = diagnostics(run["observation"], period)
    require(diag == run["diagnostics"], "CBJ2 diagnostics disagree with client trace")
    return metrics, diag


def control(data):
    writes = PAIR_WAVES * journal.PEERS
    rate = journal.PEERS * 1_000_000_000 // PAIR_PERIOD
    lines = ["### Matched CBJ2 arrival spacing", "",
             f"{writes:,} writes per fresh store at {rate:,}/s. The same {journal.PEERS} peers insert once "
             f"and update each key {PAIR_WAVES-1} times. Each peer is due every {PAIR_PERIOD/1e6:g} ms. "
             f"Staggered starts are {PAIR_PERIOD/journal.PEERS/1e3:g} µs apart. Both orders run on the "
             "same CPU assignment as the sweep.", "",
             "| Arrival | ACKs/s | Actual send gap p50 µs | Scheduled p50 / p99 ms | Driver lag p99 ms "
             "| Send to ACK p99 ms | Peak due / unsent / submitted | Writes/commit | Drain past deadline ms |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for run, arrival in zip(data["pairs"], ARRIVALS, strict=True):
        require(run["arrival"] == arrival, "unexpected CBJ2 arrival order")
        metrics, diag = verified(run, PAIR_PERIOD, PAIR_WAVES, data["placement"],
                                 staggered=arrival == "staggered")
        times = metrics["latency"]
        lines.append(
            f"| {arrival} | {metrics['replies_per_second']:,.0f} | {diag['send_gap_p50_ns']/1e3:.2f} | "
            f"{times['p50_ns']/1e6:.3f} / {times['p99_ns']/1e6:.3f} | {diag['send_lag_p99_ns']/1e6:.3f} | "
            f"{diag['split']['response']['p99_ns']/1e6:.3f} | {metrics['max_due_pending']} / "
            f"{diag['peak_due_unsubmitted']} / {diag['backlog']['submitted_peak']} | "
            f"{metrics['group_commit_avg_batch_size']:.2f} | "
            f"{(metrics['elapsed_ns']-PAIR_WAVES*PAIR_PERIOD)/1e6:.3f} |")
    lines += ["", "Actual gaps use consecutive first successful send attempts across all sockets. "
              "Unsent includes partially submitted writes. Peaks may occur at different times. "
              "Drain counts only time after the common offered window. The same journal, recovery "
              "and retry checks apply to both arrival patterns."]
    return "\n".join(lines)


def render(data):
    require(data["schema"] == 3 and len(data["runs"]) == len(schedule()), "incomplete CBJ2 rate sweep")
    location = placement(data["placement"])
    lines = ["### Durable CBJ2 writes across offered rates", "",
             f"{location} Each fresh store receives {WAVES} waves of {journal.PEERS} simultaneous "
             "scheduled writes. The sweep repeats in reverse order.", "",
             "| Offered/s | ACKs/s | Scheduled p50 / p99 ms | Driver lag p99 ms | Send to ACK p99 ms "
             "| Peak due / submitted | ACKs by deadline | Writes/commit |",
             "| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for run, period in zip(data["runs"], schedule(), strict=True):
        metrics, diag = verified(run, period, WAVES, data["placement"])
        times = metrics["latency"]
        lines.append(
            f"| {diag['offered_per_s']:,} | {metrics['replies_per_second']:,.0f} | "
            f"{times['p50_ns']/1e6:.3f} / {times['p99_ns']/1e6:.3f} | {diag['send_lag_p99_ns']/1e6:.3f} | "
            f"{diag['split']['response']['p99_ns']/1e6:.3f} | "
            f"{metrics['max_due_pending']} / {diag['backlog']['submitted_peak']} | "
            f"{diag['replies_before_deadline']}/{WAVES * journal.PEERS} | "
            f"{metrics['group_commit_avg_batch_size']:.2f} |")
    lines += ["", "Scheduled latency includes driver lag up to the first successful send attempt. "
              "Send to ACK includes TCP, storage and driver wakeup. Peaks count unacknowledged writes "
              "from scheduled arrival and from final byte submission, respectively. Neither measures "
              "server queue depth. The deadline is one period after the last scheduled wave. ACKs/s "
              "includes any later drain.", "",
              "Each run verified every journal byte, recovered all writes and retried each key after "
              "restart. These short bursts test queueing and durability. Sustained capacity needs longer runs."]
    return "\n".join(lines) + "\n\n" + control(data) + "\n\n" + sync_control(data) + "\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("build", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    evidence = collect(args.compiler.resolve(), args.build.resolve())
    args.output.write_text(json.dumps(evidence, separators=(",", ":")) + "\n")
