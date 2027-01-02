# SPDX-License-Identifier: Apache-2.0
"""Open-loop CBJ2 rate sweep and paired arrival control for hosted Linux runs."""

import argparse
from bisect import bisect_right
from itertools import pairwise
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import cadence
from column import revision
import journal_load as journal
import latency
from mvp import host
import stalls
from summary import require

PERIODS = (40_000_000, 20_000_000, 10_000_000, 5_000_000)
WAVES = 8
PAIR_WAVES = 64
PAIR_PERIOD = 10_000_000
ARRIVALS = ("burst", "staggered", "staggered", "burst")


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


def collect(compiler, build):
    plan = latency.placement()
    placement(plan)
    bins = {name: build / name / "program" for name in ("journal_server", "recover64")}

    def trial(period, waves, arrival):
        with TemporaryDirectory(dir=build) as work:
            run = journal.measure(Path(work), compiler, bins, "CBJ2", waves, period=period,
                                  staggered=arrival == "staggered")
        run.update(period_ns=period, diagnostics=diagnostics(run["observation"], period))
        return run

    with latency.pinned(plan):
        runs = [trial(period, WAVES, "burst") for period in schedule()]
        pairs = [dict(trial(PAIR_PERIOD, PAIR_WAVES, arrival), arrival=arrival) for arrival in ARRIVALS]
    return dict(schema=2, runs=runs, pairs=pairs, placement=plan, host=host(build), compiler=revision(compiler),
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
    require(data["schema"] == 2 and len(data["runs"]) == len(schedule()), "incomplete CBJ2 rate sweep")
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
    return "\n".join(lines) + "\n\n" + control(data) + "\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("build", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    evidence = collect(args.compiler.resolve(), args.build.resolve())
    args.output.write_text(json.dumps(evidence, separators=(",", ":")) + "\n")
