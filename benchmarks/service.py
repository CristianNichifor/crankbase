# SPDX-License-Identifier: Apache-2.0
"""Bounded TCP, publication, checkpoint and restart trials on Linux."""

import argparse
from contextlib import ExitStack
from hashlib import sha256
import json
from pathlib import Path
import socket
import struct
import subprocess
from tempfile import TemporaryDirectory
from time import perf_counter_ns, sleep

import latency
import caps
import cadence
import admission_load
import tenant_cost
import tenant_load
import wal_trial
import commit_probe
import commit_timing
import checkpoint_budget
import history
import sustained
import stalls
import journal_load
import rotation_load
import paired_latency
import generation_load
import export_load
import retry_load
from mvp import ROOT, PROFILES, host, revision
from resident import serve
from session import verify_store
from summary import require
from test_checkpoint import image, live
from test_hybrid import batch, manifest
from test_row import frame
from test_row_server import insert, receive
from writers import validate_context, row_store, FRAMES

LIMITS = {name: "1MiB" for name in ("rowserver", "rowreader", "session", "rowgate")}
LIMITS.update({name: "4MiB" for name in ("server", "reader")})
GENERATION_PROGRAMS = [mode + suffix for mode in ("online", *export_load.MODES) for suffix in ("", "_io")]
LIMITS.update({name: "8MiB" for name in ("stall", "socket_trace", *GENERATION_PROGRAMS, "pinned_current", "journal_server", "rotate", "journal_current", "journal_sealed", "journal_tail", "updates", "current", "archive", "loader", "hybrid", "hybridserver", "hotreader", "checkpoint",
                                         "restore", "checkgate", "hybridgate", "cap8", "cap16", "probe", "deferred",
                                         "sliced", "blocked", "paced", "nagle", "nodelay",
                                         "digest_trial", "journal_trial", "recover", "policy",
                                         "journal64_trial", "recover64", "tenants")})
RETRY_BINS = tuple(f"{name}{cap}" for name in ("intake", "retry") for cap in (16, 32, 64))
LIMITS.update(dict.fromkeys(RETRY_BINS, "8MiB"))
PERIOD = 4_000_000
TAILS = (1, 17, 255, 256)


def records(order):
    return [frame(seq, seq, [(key, key * 5, False)]) for seq, key in enumerate(order, 1)]


def row_trial(work, compiler, binary, clients):
    work = work / f"row-{clients}"
    work.mkdir()
    folder = work / "store"
    folder.mkdir()
    samples = []
    with serve(compiler, binary, work) as (first, _), ExitStack() as stack:
        peers = [first]
        for _ in range(clients - 1):
            peer = stack.enter_context(socket.create_connection(first.getpeername(), timeout=15))
            peer.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            peers.append(peer)
        # One outstanding insert per peer, with a fixed schedule even after
        # a late response. Take individual completion times as sockets wake.
        from select import select
        start = perf_counter_ns()
        for offset in range(0, FRAMES, clients):
            due = offset // clients * PERIOD
            sleep(max(0, (due - (perf_counter_ns() - start)) / 1e9))
            pending = {}
            for i, peer in enumerate(peers):
                key = offset + i + 1
                packet = insert(key, key * 5)
                sample = dict(key=key, due_ns=due, send_ns=perf_counter_ns() - start)
                samples.append(sample)
                pending[peer] = sample
                peer.sendall(packet)
            while pending:
                ready = select(list(pending), [], [], 15)[0]
                if not ready:
                    raise TimeoutError("Row TCP acknowledgement timeout")
                for peer in ready:
                    seq, high = receive(peer)
                    pending.pop(peer).update(end_ns=perf_counter_ns() - start, sequence=seq, high=high)
    ordered = sorted(samples, key=lambda x: x["sequence"])
    store = verify_store(folder, records([s["key"] for s in ordered]), FRAMES)
    return dict(samples=samples, store=store, **row_metrics(samples, clients))


def row_metrics(samples, clients):
    require(len(samples) == FRAMES, "missing TCP insert")
    after = 0
    for offset in range(0, FRAMES, clients):
        due = offset // clients * PERIOD
        wave = samples[offset:offset + clients]
        for i, sample in enumerate(wave):
            require(all(type(sample[k]) is int for k in ("key", "due_ns", "send_ns", "end_ns", "sequence", "high"))
                    and sample["key"] == offset + i + 1 and sample["due_ns"] == due
                    and max(due, after) <= sample["send_ns"] < sample["end_ns"]
                    and offset < sample["sequence"] <= sample["high"] <= offset + clients,
                    "invalid TCP insert schedule or reply")
            after = sample["send_ns"]
        after = max(item["end_ns"] for item in wave)
    ordered = sorted(samples, key=lambda x: x["sequence"])
    require([s["sequence"] for s in ordered] == list(range(1, FRAMES + 1)), "duplicate durable sequence")
    sizes = []
    pos = 0
    while pos < FRAMES:
        high = ordered[pos]["high"]
        group = ordered[pos:high]
        require(all(s["high"] == high for s in group) and
                max(s["send_ns"] for s in group) < min(s["end_ns"] for s in group),
                "impossible group acknowledgement")
        sizes.append(high - pos)
        pos = high
    replies = b"".join(struct.pack("<QQ", s["sequence"], s["high"]) for s in samples)
    return dict(group_sizes=sizes, group_commit_avg_batch_size=FRAMES / len(sizes),
                reply_sha256=sha256(replies).hexdigest(),
                latency=latency.describe([s["end_ns"] - s["due_ns"] for s in samples]))


def render_row(trials):
    lines = ["### Row TCP inserts", "", "| Peers | Commits | Inserts/commit | p50 ms | p95 ms | p99 ms | Max ms |",
             "| ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for clients, trial in zip((1, 4), trials, strict=True):
        samples = trial["samples"]
        metrics = row_metrics(samples, clients)
        require(all(trial[k] == v for k, v in metrics.items()), "Row metrics differ from replies")
        order = [s["key"] for s in sorted(samples, key=lambda x: x["sequence"])]
        require(trial["store"] == row_store(records(order)), "TCP files differ from committed sequence")
        times = " | ".join(f"{metrics['latency'][k + '_ns'] / 1e6:.3f}" for k in ("p50", "p95", "p99", "max"))
        lines.append(f"| {clients} | {len(metrics['group_sizes'])} | "
                     f"{metrics['group_commit_avg_batch_size']:.2f} | {times} |")
    lines += ["", "128 distinct key/value inserts per store, including the first reply. One wave every 4 ms. "
              "The client waits for each wave to finish and charges any delay to the original schedule."]
    return "\n".join(lines)


def checkpoint_sizes(work=None, bins=None):
    rows = [tuple(1500 * i + j for j in range(1500)) for i in range(256)]
    output = []
    log = b""
    previous = 0
    for n in TAILS:
        packet = batch(n, rows[previous:n])
        log += packet
        expected = image(manifest(log, 1500, n, n), rows[:n])
        if work is not None:
            for name, request in (("hybrid", packet), ("checkpoint", b"")):
                answer = subprocess.check_output(latency.worker_command(bins[name]), cwd=work, input=request, timeout=30)
                require(answer == f"{n}\n".encode(), "unexpected checkpoint prefix")
            actual = (work / "HYBRID.CHECKPOINT").read_bytes()
            require(actual == expected and (work / "HYBRID.WAL").read_bytes() == log, "incorrect checkpoint bytes")
            require(subprocess.check_output(latency.worker_command(bins["restore"]), cwd=work, timeout=30)
                    == live(rows[:n]), "checkpoint restore differs from live values")
        output.append(dict(rows=n, checkpoint_bytes=len(expected), sha256=sha256(expected).hexdigest(),
                           retained_wal_bytes=len(log)))
        previous = n
    return output


def render(data, profile):
    import chunk_flush
    import crash_load
    import hybrid_load
    import read_load
    import row_overlap
    import stress
    validate_context(data, LIMITS)
    require(profile in PROFILES and data["profile"] == profile and data["heap_limits"] == LIMITS,
            "wrong service profile or limits")
    cpus = data["affinity"]
    isolation = latency.describe_placement(cpus) + " " + sustained.verify_placements(data, cpus)
    hashes = data["binary_sha256"]
    require(len({hashes[n] for n in RETRY_BINS}) == len(RETRY_BINS), "intake probes reused a binary")
    require(len({hashes[key] for key in ("probe", "cap8", "cap16", "updates", "deferred")}) == 5,
            "commit variants must have distinct binaries")
    require(len({hashes[key] for key in ("archive", "blocked", "paced")}) == 3
            and hashes["loader"] != hashes["sliced"], "archive variants reused a binary")
    require(len({hashes[key] for key in ("updates", "nagle", "nodelay")}) == 3,
            "TCP controls reused a binary")
    require(len({hashes[key] for key in ("updates", "stall", "journal_server", "socket_trace", "online")}) == 5,
            "writer, stall and journal binaries must differ")
    require(len({hashes[key] for key in GENERATION_PROGRAMS}) == len(GENERATION_PROGRAMS),
            "online writer, export policies and diagnostic programs must be distinct")
    require(hashes["journal_trial"] != hashes["journal64_trial"] and hashes["recover"] != hashes["recover64"],
            "journal versions reused a binary")
    require(data["sizes"] == checkpoint_sizes(), "compact checkpoint sizes or hashes differ")
    sizes = ["### Compact checkpoint files", "", "| Rows | Live bytes | Checkpoint bytes | Retained WAL bytes |",
             "| ---: | ---: | ---: | ---: |"]
    for entry in data["sizes"]:
        sizes.append(f"| {entry['rows']} | {entry['rows'] * 12000:,} | {entry['checkpoint_bytes']:,} | "
                     f"{entry['retained_wal_bytes']:,} |")
    sizes += ["", "One full-width fixed segment occupies 3,072,080 bytes. The compact snapshot uses "
              "88 bytes of metadata. The authoritative WAL and its 64-byte manifest remain on disk."]
    return "\n\n".join(["## Service and recovery trials",
        f"{isolation} Shared host scheduling and storage can affect every result. Targets are descriptive. "
        "Nearest-rank p99.9 equals the maximum below 1,000 observations.",
        paired_latency.render(data["paired_latency"], profile, cpus),
        generation_load.render(data["generations"], profile, cpus),
        retry_load.render(data["retry_load"], profile, cpus),
        journal_load.render(data["journal_load"], profile, cpus),
        rotation_load.render(data["rotation"], data["journal_load"]["endurance"]),
        "The following sustained baseline, stall trace, timing, batch and cadence experiments use the "
        "CVM1 control. Admission and history export also retain CVM1.",
        sustained.render(data["sustained"], profile),
        stalls.render(data["stall"], data["sustained"]["runs"][-1], profile, cpus),
        commit_timing.render(data["timing"], profile), caps.render(data["caps"], profile),
        cadence.render(data["cadence"], profile, cpus), wal_trial.render(data["wal_trial"]),
        admission_load.render(data["admission"], profile), tenant_cost.render(data["tenants"], profile),
        tenant_load.render(data["tenant_load"], profile),
        history.render(data["archive"], data["sustained"]["runs"][-1]["samples"], profile, cpus),
        checkpoint_budget.render(data["checkpoint_budget"], profile),
        stress.render(data["stress"], profile), render_row(data["row"]),
        read_load.render(data["reads"], profile), hybrid_load.render(data["hybrid"]),
        chunk_flush.render(data["flush"], profile), "\n".join(sizes),
        crash_load.render(data["recovery"]), row_overlap.render(data["overlap"])])


def collect(compiler, directory, profile):
    # Build diagnostic variants in disposable directories so release sources,
    # binaries and the original sustained trial remain independent controls.
    with TemporaryDirectory() as tmp:
        work = Path(tmp)
        bins = {name: directory / name / "program" for name in LIMITS}
        bins["probe"] = commit_probe.build(compiler, work)
        bins.update(caps.build(compiler, work))
        return measure(compiler, bins, profile)


def measure(compiler, bins, profile):
    import chunk_flush
    import crash_load
    import hybrid_load
    import read_load
    import row_overlap
    import stress
    plan = latency.placement()
    with TemporaryDirectory() as temp:
        result = dict(engine=revision(ROOT), compiler=revision(compiler), host=host(Path(temp)), profile=profile,
                      affinity=plan, heap_limits=LIMITS,
                      binary_sha256={k: sha256(v.read_bytes()).hexdigest() for k, v in bins.items()})
    with latency.pinned(plan):
        with TemporaryDirectory() as tmp:
            work = Path(tmp)
            result["journal_load"] = journal_load.collect(work, compiler, bins, profile)
            result["rotation"] = rotation_load.collect(work, compiler, bins, result["journal_load"]["endurance"])
        for name, fn, args in (
            ("timing", commit_timing.collect, (compiler, bins, profile)),
            ("paired_latency", paired_latency.collect, (compiler, bins, profile)),
            ("generations", generation_load.collect, (compiler, bins, profile, plan)),
            ("retry_load", retry_load.collect, (compiler, bins, profile, plan)),
            ("stall", stalls.collect, (compiler, bins, profile)),
            ("caps", caps.collect, (compiler, bins, profile)),
            ("cadence", cadence.collect, (compiler, bins, profile)),
            ("wal_trial", wal_trial.collect, (bins,)),
            ("admission", admission_load.collect, (compiler, bins, profile)),
            ("tenant_load", tenant_load.collect, (compiler, bins, profile)),
            ("tenants", tenant_cost.collect, (bins, profile)),
            ("checkpoint_budget", checkpoint_budget.collect, (compiler, bins, profile)),
            ("row", lambda work: [row_trial(work, compiler, bins["rowserver"], n) for n in (1, 4)], ()),
            ("sizes", checkpoint_sizes, (bins,)), ("reads", read_load.collect, (compiler, bins, profile)),
            ("hybrid", hybrid_load.collect, (compiler, bins)), ("flush", chunk_flush.collect, (compiler, bins, profile)),
            ("stress", stress.collect, (compiler, bins, profile)), ("recovery", crash_load.collect, (compiler, bins)),
        ):
            with TemporaryDirectory() as tmp:
                result[name] = fn(Path(tmp), *args)
        with TemporaryDirectory() as tmp:
            work = Path(tmp)
            result["sustained"] = sustained.collect(work, compiler, bins, profile)
            result["archive"] = history.collect(work, work / "64/store", compiler, bins, profile, plan)
    # This separate pipe test uses ordinary host scheduling.
    with TemporaryDirectory() as tmp:
        result["overlap"] = row_overlap.collect(Path(tmp), bins)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compiler", type=Path, required=True)
    parser.add_argument("--bin-dir", type=Path, required=True)
    parser.add_argument("--profile", choices=PROFILES, default="smoke")
    parser.add_argument("--receipt", type=Path, required=True)
    args = parser.parse_args()
    result = collect(args.compiler.resolve(), args.bin_dir.resolve(), args.profile)
    args.receipt.write_text(json.dumps(result, indent=2) + "\n")
    print(render(result, args.profile))
