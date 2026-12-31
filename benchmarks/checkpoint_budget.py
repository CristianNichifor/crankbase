# SPDX-License-Identifier: Apache-2.0
"""Compare serial and rate-limited Hybrid checkpoint launches during pinned reads."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import struct
import subprocess
from time import perf_counter_ns, sleep

from latency import worker_command
import read_load as load
from resident import prepare, serve
from summary import require

GAP_NS = 40_000_000
ORDERS = (("control", "unpaced", "paced"), ("paced", "unpaced", "control"))


def paced(origin, window, folder, executable):
    command = worker_command(executable)
    times = []
    earliest = 0
    while earliest < window:
        start = perf_counter_ns() - origin
        if start >= window:
            break
        if start < earliest:
            sleep((earliest - start) / 1e9)
            continue
        reply = subprocess.check_output(command, cwd=folder, timeout=30)
        end = perf_counter_ns() - origin
        require(reply == f"{load.TAIL}\n".encode(), "unexpected paced checkpoint reply")
        times.append(dict(start_ns=start, end_ns=end, rows=int(reply)))
        # A late invocation resets the next eligible time. Never repay missed
        # launches by shortening the gap or allowing overlapping processes.
        earliest = start + GAP_NS
    return times


def measure(peer, waves, oracle, mode, folder, bins, raw):
    if mode == "control":
        return dict(mode=mode, reads=load.trial([peer], waves, oracle))

    folder.mkdir()
    packet = struct.pack("<4sHHIQ", b"CBH1", load.COLUMNS, 0, load.TAIL, 1) + raw
    reply = subprocess.check_output(worker_command(bins["hybrid"]), input=packet, cwd=folder, timeout=30)
    require(reply == f"{load.TAIL}\n".encode(), "could not initialize checkpoint store")
    window = waves * load.PERIOD_NS
    runner = paced if mode == "paced" else load.checkpoints
    with ThreadPoolExecutor(1) as pool:
        job = None

        def launch(origin):
            nonlocal job
            job = pool.submit(runner, origin, window, folder, bins["checkpoint"])

        reads = load.trial([peer], waves, oracle, launch)
        times = job.result()
    restored = subprocess.check_output(worker_command(bins["restore"]), cwd=folder, timeout=30)
    require(restored == raw, "checkpoint did not restore the submitted 255 rows")
    result = dict(mode=mode, reads=reads, checkpoints=times, restore_sha256=sha256(restored).hexdigest(),
                  checkpoint_bytes=(folder / "HYBRID.CHECKPOINT").stat().st_size)
    result["metrics"] = metrics(result, window)
    return result


def collect(work, compiler, bins, profile):
    prepare(work, bins["loader"], profile)
    waves = load.WAVES[profile]
    raw = load.payload()
    oracle = load.answers(profile)
    rounds = []
    with serve(compiler, bins["server"], work) as (peer, _):
        for number, order in enumerate(ORDERS):
            rounds.append([measure(peer, waves, oracle, mode, work / f"{number}-{mode}", bins, raw)
                           for mode in order])
    return dict(profile=profile, period_ns=load.PERIOD_NS, checkpoint_period_ns=GAP_NS, rounds=rounds)


def metrics(run, window):
    times = run["checkpoints"]
    require(isinstance(times, list) and 1 <= len(times) <= load.MAX_CHECKPOINTS,
            "missing or excessive checkpoint launches")
    require(run["restore_sha256"] == load.restored_digest() and type(run["checkpoint_bytes"]) is int
            and run["checkpoint_bytes"] == 88 + 8 * load.COLUMNS * load.TAIL, "invalid restored checkpoint")
    stream = run["reads"]["streams"][0]
    earliest = completed = overlaps = 0
    for interval in times:
        start, end = interval["start_ns"], interval["end_ns"]
        require(type(start) is int and type(end) is int and earliest <= start < window and end > start
                and type(interval["rows"]) is int and interval["rows"] == load.TAIL,
                "invalid checkpoint interval or launch gap")
        earliest = max(end, start + GAP_NS) if run["mode"] == "paced" else end
        completed += end <= window
        overlaps += any(start < r["end_ns"] and r["send_ns"] < end for r in stream)
    slots = (window + GAP_NS - 1) // GAP_NS
    return dict(checkpoint_count=len(times), completed_in_window=completed, overlaps=overlaps,
                skipped_slots=slots - len(times) if run["mode"] == "paced" else None,
                drain_ns=max(0, times[-1]["end_ns"] - window))


def render(data, profile):
    require(profile in load.WAVES and data["profile"] == profile and data["period_ns"] == load.PERIOD_NS
            and data["checkpoint_period_ns"] == GAP_NS and len(data["rounds"]) == len(ORDERS),
            "unexpected checkpoint pacing profile")
    oracle = load.answers(profile)
    waves = load.WAVES[profile]
    window = waves * load.PERIOD_NS
    lines = ["### Checkpoint pacing during scheduled reads", "",
             "| Pair | Mode | Replies/s | Read p99 ms | p99 vs control | <15% | "
             "Launched | Finished in window | Overlapping | Skipped slots |",
             "| ---: | --- | ---: | ---: | ---: | --- | ---: | ---: | ---: | ---: |"]
    costs = []
    for number, (order, runs) in enumerate(zip(ORDERS, data["rounds"], strict=True), 1):
        require([r["mode"] for r in runs] == list(order), "changed checkpoint trial order")
        for run in runs:
            load.report(run["reads"], 1, waves, oracle)
        control = runs[order.index("control")]
        require(set(control) == {"mode", "reads"}, "checkpoint activity in control")
        baseline = control["reads"]["latency"]["p99_ns"]
        for run in runs:
            reads = run["reads"]
            rate = waves * 1e9 / max(window, reads["streams"][0][-1]["end_ns"])
            tail = reads["latency"]["p99_ns"]
            mode = run["mode"]
            label = f"| {number} | {mode} | {rate:.1f} | {tail / 1e6:.3f} |"
            if mode == "control":
                lines.append(label + " — | — | 0 | 0 | 0 | — |")
                continue
            actual = metrics(run, window)
            require(actual == run["metrics"], "checkpoint totals differ from intervals")
            verdict = "Yes" if tail * 100 < baseline * 115 else "No"
            if not actual["overlaps"]:
                verdict = "No overlap"
            skipped = actual["skipped_slots"] if mode == "paced" else "—"
            change = f"{(tail / baseline - 1)*100:+.2f}%"
            if change == "+15.00%" and verdict == "Yes":
                change = "<+15.00%"
            lines.append(f"{label} {change} | {verdict} | {actual['checkpoint_count']} | "
                         f"{actual['completed_in_window']} | {actual['overlaps']} | {skipped} |")
        rates = {r["mode"]: r["metrics"]["completed_in_window"] * 1e9 / window
                 for r in runs if r["mode"] != "control"}
        costs.append(f"pair {number} {rates['unpaced']:.1f} → {rates['paced']:.1f}/s")
    lines += ["", "Completed checkpoints per second, unpaced → paced across the offered window, "
              + ", ".join(costs) + ".", "", f"One pinned connection, {waves} projections per trial at 5 ms intervals. "
              "Both orders include one warm-up per mode. Latency starts at scheduled arrival. "
              "Each background run repeatedly checkpoints a fresh, separate 255-row Hybrid store. "
              f"Unpaced launches run serially up to {load.MAX_CHECKPOINTS} times. Paced launches have "
              "a minimum 40 ms start gap and skip unused slots without catch-up.",
              "", "Completion counts exclude checkpoint drain beyond the offered window. Overlap counts "
              "checkpoint process intervals intersecting at least one query from send to reply. "
              "This includes process startup and cannot establish simultaneous device I/O. "
              "The final checkpoint of each run restored the exact input rows."]
    return "\n".join(lines)
