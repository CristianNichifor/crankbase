# SPDX-License-Identifier: Apache-2.0
"""Manual Linux qualification of the first two full-size CBJ2 ring reuses."""

import argparse
from contextlib import ExitStack
from hashlib import file_digest
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic

from export_load import journal_digest, schedule
import generation_load as g
import journal_load
import journal_oracle
import latency
from mvp import host
from resident import serve
import stress
from summary import require
import sustained
from test_row import checksum, word
from test_row_server import receive


GENERATIONS = 17
SLOTS = 16
MINIMUM = 20 << 30
PROGRAMS = ("online", "export_generation", "pinned_current")


def space(path, windows=None):
    # Allow one footer per row, both PAX copies, receipts and spare space.
    required = MINIMUM if windows is None else windows * g.SPAN * (sustained.FRAME_BYTES + 44) + (6 << 30)
    free = shutil.disk_usage(path).free
    require(free >= required, f"Insufficient disk on {path}. Need {required:,} bytes, have {free:,}.")
    return free


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def write(path, data):
    with path.open("x") as stream:
        json.dump(data, stream, separators=(",", ":"), allow_nan=False)
        stream.write("\n")


def journal(generation):
    return f"j{generation:016x}"


def probe(peer, generation, pressure):
    high = generation * g.SPAN
    version = high // g.CLIENTS
    peer.settimeout(300)
    refused = None
    if pressure:
        peer.sendall(sustained.packet(0, version + 1))
        refused = list(receive(peer))
        require(refused == [0, high], "expected capacity refusal without mutation")
    replies = bytearray()
    for key in range(g.CLIENTS):
        peer.sendall(sustained.packet(key, version))
        replies.extend(stress.REPLY.pack(*receive(peer)))
    live = g.live(peer, high)
    peer.setblocking(False)
    return dict(refused=refused, retries=replies.hex(), live=live)


def first_export(work, program, cpu, peers):
    # Preserve all TCP sessions even when export exceeds the idle deadline.
    # An exact retry after publication may itself complete the cutover.
    heartbeats = []
    with g.process(work, program, cpu) as child:
        deadline = monotonic() + 240
        while child.poll() is None:
            require(monotonic() < deadline, "first export exceeded its budget")
            try:
                child.wait(timeout=3)
            except subprocess.TimeoutExpired:
                cycle = bytearray()
                for key, peer in enumerate(peers):
                    peer.settimeout(10)
                    peer.sendall(sustained.packet(key, SLOTS * g.SPAN // g.CLIENTS))
                    cycle.extend(stress.REPLY.pack(*receive(peer)))
                    peer.setblocking(False)
                heartbeats.append(cycle.hex())
        require(child.returncode == 0 and child.stdout.read() == b"1\n", "expected first export")
    return heartbeats


def release(reader):
    output, _ = reader.communicate(b"R", timeout=300)
    require(reader.returncode == 0, "sealed snapshot failed")
    return stress.digest(output)


def collect(work, compiler, bins, out, identity):
    data = dict(identity=identity, span=g.SPAN, free_bytes=space(work), plan=latency.placement(),
                host=host(work), heap_limit_bytes=8 << 20,
                programs={name: digest(bins[name]) for name in PROGRAMS}, heads=[], windows=[])
    store = work / "store"
    store.mkdir()
    children = []
    with latency.pinned(data["plan"]), ExitStack() as snapshots:
        with (work / "switches").open("xb") as trace, serve(
                compiler, bins["online"], work, places=g.CLIENTS, stdout=trace,
                on_start=children.append) as (first, _), ExitStack() as clients:
            peers = stress.connections(first, clients, g.CLIENTS)
            pid = children[0].pid
            data["masks"] = latency.writer_masks(pid)
            for gen in range(1, GENERATIONS + 1):
                space(work, GENERATIONS - gen + 1)
                run = g.drive(peers, pid, (gen - 1) * g.SPAN)
                schedule(run, (gen - 1) * g.SPAN)
                write(out / f"window-{gen:02}.json", run)
                print(f"Generation {gen} acknowledged through {gen * g.SPAN:,}", file=sys.stderr, flush=True)
                if gen == 16:
                    data["pressure16"] = probe(first, gen, True)
                    data["heads"].append(digest(store / "ACTIVE"))
                    reader = snapshots.enter_context(g.process(work, bins["pinned_current"], data["plan"]["worker"]))
                    g.snapshot(reader, 15 * g.SPAN)
                    space(work, 1)
                    data["heartbeats"] = first_export(work, bins["export_generation"], data["plan"]["worker"], peers)
                    require((store / journal(1)).is_file(), "pinned journal reclaimed early")
            data["pressure17"] = probe(first, 17, True)
            data["heads"].append(digest(store / "ACTIVE"))
        data["switches"] = list(map(int, (work / "switches").read_text().splitlines()))
        data["snapshot15"] = release(reader)
        # Capture first and second journals before the next cleanup. The
        # remaining fifteen are checked from the final store after restart.
        data["retired"] = {journal(n): digest(store / journal(n)) for n in (1, 2)}
        for gen in range(1, GENERATIONS + 1):
            path = out / f"window-{gen:02}.json"
            run = json.loads(path.read_bytes())
            data["windows"].append(dict(sha256=digest(path), seals=g.seals(store, gen, run)))
        space(work, 0)
        data["exported"] = g.export(work, bins)
        require(data["exported"] == 2, "expected second publication")
        # Reopening the full seventeenth span completes the second reuse.
        with serve(compiler, bins["online"], work, places=1, stdout=subprocess.DEVNULL) as (peer, _):
            data["restart"] = probe(peer, 17, False)
        with g.process(work, bins["pinned_current"], data["plan"]["worker"]) as terminal:
            g.snapshot(terminal, 17 * g.SPAN)
            data["snapshot17"] = release(terminal)
    data["files"] = journal_load.files(store)
    write(out / "receipt.json", data)


def active(generation, metadata, manifests):
    sizes, seals = [0] * SLOTS, [0] * SLOTS
    retired = generation - SLOTS
    if retired:
        sizes[retired - 1] = retired
        seals[retired - 1] = checksum(b"".join(manifests[:retired]))
    for number in range(retired + 1, generation):
        sizes[(number-1) % SLOTS], seals[(number-1) % SLOTS] = metadata[number-1]
    return g.fingerprint([0x31474243, 2 if retired else 1, g.SPAN, generation, *sizes, *seals])


def expected_probe(run, gen, pressure):
    high = gen * g.SPAN
    latest = [s["sequence"] for s in run["samples"][-g.CLIENTS:]]
    replies = b"".join(stress.REPLY.pack(seq, high) for seq in latest)
    live = b"".join(sustained.packet(k, high // g.CLIENTS, seq) for k, seq in enumerate(latest))
    return dict(refused=[0, high] if pressure else None, retries=replies.hex(), live=stress.digest(live))


def verify(out, identity):
    data = json.loads((out / "receipt.json").read_bytes())
    require(data["identity"] == identity and data["span"] == g.SPAN and data["free_bytes"] >= MINIMUM
            and data["heap_limit_bytes"] == 8 << 20,
            "different revision, generation size or insufficient disk")
    require(set(data["programs"]) == set(PROGRAMS) and len(set(data["programs"].values())) == 3
            and all(re.fullmatch("[0-9a-f]{64}", v) for v in data["programs"].values()), "invalid program hashes")
    placement = latency.describe_placement(data["plan"])
    latency.check_masks(data["masks"], data["plan"])
    switches = data["switches"]
    require(len(switches) == 32 and all(type(v) is int and v > 0 for v in switches)
            and switches[::2] == [n*g.SPAN for n in range(1, 17)], "writer cutover sequence differs")
    require(len(data["windows"]) == GENERATIONS and data["exported"] == 2, "incomplete run")
    files, retired, metadata, manifests, rows = {}, {}, [], [], []
    previous_end = 0
    for gen, window in enumerate(data["windows"], 1):
        path = out / f"window-{gen:02}.json"
        raw = path.read_bytes()
        require(stress.digest(raw) == window["sha256"], "window SHA-256 mismatch")
        run = json.loads(raw)
        base = (gen - 1) * g.SPAN
        records, groups = schedule(run, base)
        samples = run["samples"]
        require(type(run["start_ns"]) is int and run["start_ns"] > previous_end, "overlapping schedules")
        previous_end = run["start_ns"] + max(s["end_ns"] for s in samples)
        if gen < 16:
            last = samples[records[-1]]
            require(switches[gen * 2 - 1] <= last["end_ns"] - last["send_ns"], "impossible cutover")
        size, seal = g.metadata(window["seals"], groups, gen)
        metadata.append((size, seal))
        target = retired if gen <= 2 else files
        target[journal(gen)] = journal_digest(records, groups, window["seals"], base)
        if gen <= 2:
            hashes, state = journal_oracle.pax(samples, base=base, generation=gen)
            files.update(hashes)
            body = struct.pack("<7Q", 0x314D4247, 1, g.SPAN, gen, size, seal, state)
            manifests.append(body + word(checksum(body)))
            files[f"m{gen:016x}"] = stress.digest(manifests[-1])
        if gen == 15:
            require(data["snapshot15"] == expected_probe(run, gen, False)["live"], "old snapshot changed")
        if gen in (16, 17):
            expected = expected_probe(run, gen, True)
            require(data[f"pressure{gen}"] == expected, "capacity or latest retry mismatch")
            if gen == 16:
                require(all(h == expected["retries"] for h in data["heartbeats"]), "export retry changed")
            else:
                require(data["snapshot17"] == expected["live"] and data["restart"] == dict(expected, refused=None),
                        "terminal snapshot or restart retry differs")
        stats = latency.describe([s["end_ns"] - s["due_ns"] for s in samples])
        peak = max(m["peak_kib"] for m in run["memory"])
        rows.append(f"| {gen} | {base + g.SPAN:,} | {len(groups):,} | {stats['p50_ns']/1e6:.3f} | "
                    f"{stats['p99_ns']/1e6:.3f} | {peak/1024:.2f} |")
    require(data["heads"] == [active(n, metadata, manifests) for n in (16, 17)], "wrong pressure ancestry")
    files["ACTIVE"] = active(18, metadata, manifests)
    files[journal(18)] = stress.digest(b"")
    require(data["files"] == files and data["retired"] == retired, "wrong persisted bytes or reclamation")
    return "\n".join(["## CBJ2 full-size rollover", "",
                      f"Engine `{identity['engine']}` · compiler `{identity['compiler']}`", "",
                      f"Verified {GENERATIONS*g.SPAN:,} writes across 17 independently scheduled 64-client windows. "
                      "Both capacity probes refused the next version. The reader pinned at 15 survived publication. "
                      "Restart advanced to generation 18 and all latest retries and the final sealed view matched.",
                      "", placement, "", "| Span | High LSN | Commits | Client p50 ms | Client p99 ms | Peak writer MiB |",
                      "| ---: | ---: | ---: | ---: | ---: | ---: |", *rows, "",
                      "Scheduled latencies exclude inter-window work, exports and recovery. "
                      "Only generations 1 and 2 were exported. This run measures correctness under delayed publication.",
                      "", f"Receipt SHA-256 `{digest(out / 'receipt.json')}`"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--compiler", type=Path)
    parser.add_argument("--build", type=Path)
    parser.add_argument("--verify", metavar="RECEIPT_SHA256", help="replay an extracted hosted artifact")
    args = parser.parse_args()
    identity = {k: os.environ[v] for k, v in (("engine", "ENGINE_REV"), ("compiler", "COMPILER_REV"),
                                               ("run_id", "GITHUB_RUN_ID"), ("attempt", "GITHUB_RUN_ATTEMPT"))}
    if args.verify is not None:
        require(digest(args.out / "receipt.json") == args.verify, "receipt SHA-256 mismatch")
    else:
        if not (args.build and args.compiler):
            parser.error("--build and --compiler are required for collection")
        require(os.getenv("GITHUB_ACTIONS") == "true" and os.getenv("GITHUB_REF") == "refs/heads/dev" and os.getenv("GITHUB_EVENT_NAME") == "workflow_dispatch",
                "full-size collection is restricted to manual dev runs")
        args.out.mkdir()
        bins = {name: args.build.resolve() / name / "program" for name in PROGRAMS}
        with TemporaryDirectory(dir=args.out.parent) as root:
            collect(Path(root), args.compiler.resolve(), bins, args.out, identity)
    print(verify(args.out, identity))


if __name__ == "__main__":
    main()
