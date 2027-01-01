# SPDX-License-Identifier: Apache-2.0
"""Opt-in Linux pg_indexed SQL scale trial and offline receipt replay."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
import os
from pathlib import Path
import platform
import re
import socket
from tempfile import TemporaryDirectory
from threading import Barrier
from time import perf_counter_ns, sleep

import htap
from htap import require, same
import latency


CLIENTS = (8, 16, 32, 64)
PROFILES = {"smoke": (256, 16), "hosted": (4096, 128)}
PERIOD_NS = 5_000_000


def workload(profile, clients, mixed):
    keys, count = PROFILES[profile]
    writers = clients // 2
    return dict(keys=keys, groups=2 * writers, writes_per_writer=count,
                writers=writers, analytical_sessions=writers - 1 if mixed else 0,
                verifier_sessions=int(mixed), open_sessions=clients if mixed else writers,
                analytical_per_session=count // 2, analytical_sql=htap.GROUP_SQL,
                write_interval_ns=PERIOD_NS, analytical_interval_ns=2 * PERIOD_NS,
                verify="mixed only, writer 0 ACK triggers grouped SUM then c1 and c2 on a second session",
                schedule="aligned fixed deadlines, one outstanding per session, no drops",
                queue="scheduled to Python adapter entry, includes previous work and driver delay",
                scope="single serialized service, one pinned Python client CPU, setup and final audit excluded",
                limits="client overlap only, no server queue instrumentation, p999 is max below 1000 samples")


def fixture(plan):
    for key in range(plan["keys"]):
        slot, lane = divmod(key, plan["writers"])
        yield key, 1, 2 * lane + slot % 2


def changes(plan, lane):
    # Leave an immutable key in each group so zero totals never disappear.
    active = plan["keys"] // plan["writers"] - 2
    for i in range(plan["writes_per_writer"]):
        turn, slot = divmod(i, active)
        yield lane + slot * plan["writers"], turn + 1, 2 * lane + (slot + turn + 1) % 2


def invoke(due, epoch, function, *args):
    remaining = epoch + due - perf_counter_ns()
    if remaining > 0:
        sleep(remaining / 1e9)
    begin = perf_counter_ns() - epoch
    result = function(*args)
    end = perf_counter_ns() - epoch
    return dict(scheduled_ns=due, send_ns=begin, reply_ns=end), result


def measure(plan, sessions, pid):
    writers = plan["writers"]
    workers = writers + plan["analytical_sessions"]
    epoch = []
    masks = {}

    def start():
        masks.update(latency.writer_masks(pid))
        epoch.append(perf_counter_ns() + 10_000_000)

    ready = Barrier(workers, action=start, timeout=30)
    checks = []

    def stream(lane):
        session = sessions[lane]
        samples = []
        ready.wait()
        if lane >= writers:
            for i in range(plan["analytical_per_session"]):
                read, groups = invoke(i * plan["analytical_interval_ns"], epoch[0], htap.grouped, session)
                samples.append(dict(read, groups=groups))
        else:
            for i, change in enumerate(changes(plan, lane)):
                write, _ = invoke(i * plan["write_interval_ns"], epoch[0], session.update, *change)
                samples.append(dict(write, change=list(change)))
                if lane == 0 and plan["verifier_sessions"]:
                    peer = sessions[-1]
                    read, groups = invoke(write["reply_ns"], epoch[0], htap.grouped, peer)
                    point, pair = invoke(read["reply_ns"], epoch[0], peer.read, change[0])
                    checks.append(dict(read, groups=groups, point=dict(point, observed=list(pair))))
        return samples

    with ThreadPoolExecutor(workers) as pool:
        streams = list(pool.map(stream, range(workers)))
    return dict(write=streams[:writers], analytical=streams[writers:], verify=checks), masks


def trial(args, clients, mixed):
    from resident import serve

    plan = workload(args.profile, clients, mixed)
    children = []
    with TemporaryDirectory() as directory, ExitStack() as stack:
        root = Path(directory)
        (root / "store").mkdir()
        peer, _ = stack.enter_context(serve(args.compiler, args.program.resolve(), root,
                                            places=clients, on_start=children.append))
        seed = htap.Native(peer)
        for key, version, group in fixture(plan):
            seed.execute(f"INSERT INTO data (c0,c1,c2) VALUES ({key},{version},{group})", "INSERT 0 1")
        sessions = [seed]
        while len(sessions) < plan["open_sessions"]:
            connection = stack.enter_context(socket.create_connection(peer.getpeername(), timeout=30))
            sessions.append(htap.Native(connection))
        samples, masks = measure(plan, sessions, children[0].pid)
        return dict(workload=plan, masks=masks, samples=samples, final_groups=htap.grouped(seed))


def timing(sample, due, previous):
    scheduled, sent, reply = (sample[k] for k in ("scheduled_ns", "send_ns", "reply_ns"))
    require(all(type(n) is int for n in (scheduled, sent, reply)) and
            scheduled == due and max(due, previous) <= sent < reply, "sample timing")
    return reply


def histories(plan, samples):
    # The sum of both groups increments by one per mutation. Rebuild both
    # individual sums from the key model, independently of SQL responses.
    writes, checks = samples["write"], samples["verify"]
    count = plan["writes_per_writer"]
    require(len(writes) == plan["writers"] and len(checks) == count * plan["verifier_sessions"],
            "writer or verifier count")
    rows = {k: (v, g) for k, v, g in fixture(plan)}
    result = []
    for lane, stream in enumerate(writes):
        require(len(stream) == count, "write count")
        base = plan["keys"] // plan["groups"]
        totals = [base, base]
        history = [totals.copy()]
        previous = 0
        for i, change in enumerate(changes(plan, lane)):
            write = stream[i]
            previous = timing(write, i * plan["write_interval_ns"], previous)
            key, version, group = change
            old_version, old_group = rows[key]
            require(same(write["change"], change) and version == old_version and old_group // 2 == lane,
                    "mutation")
            totals[old_group % 2] -= version
            totals[group % 2] += version + 1
            rows[key] = (version + 1, group)
            history.append(totals.copy())
            if lane == 0 and checks:
                check = checks[i]
                previous = timing(check, previous, previous)
                previous = timing(check["point"], previous, previous)
                require(same(check["point"]["observed"], rows[key]), "stale immediate read")
        result.append(history)
    return result


def snapshot(read, model, writes, own=None):
    low, high = read["send_ns"], read["reply_ns"]
    values = [value for _, value in read["groups"]]
    require(len(values) == 2 * len(model) and all(type(v) is int for v in values)
            and same(read["groups"], list(enumerate(values))), "group layout")
    prefixes = []
    for lane, history in enumerate(model):
        pair = values[2 * lane:2 * lane + 2]
        prefix = sum(pair) - sum(history[0])
        require(0 <= prefix < len(history) and pair == history[prefix], "invalid grouped snapshot")
        if lane == 0 and own is not None:
            require(prefix == own, "stale post-ACK groups")
        prefixes.append(prefix)
        if prefix:
            low = max(low, writes[lane][prefix - 1]["send_ns"])
        if prefix < len(writes[lane]):
            high = min(high, writes[lane][prefix]["reply_ns"])
    return sum(prefixes), low, high, prefixes


def audit(plan, samples, final):
    require(set(samples) == {"write", "verify", "analytical"}, "streams")
    model = histories(plan, samples)
    expected = [n for history in model for n in history[-1]]
    require(same(final, list(enumerate(expected))), "final audit")
    writes = samples["write"]
    snapshots = [snapshot(read, model, writes, i + 1) for i, read in enumerate(samples["verify"])]
    require(len(samples["analytical"]) == plan["analytical_sessions"], "analytical sessions")
    for stream in samples["analytical"]:
        require(len(stream) == plan["analytical_per_session"], "analytical count")
        previous = 0
        for i, read in enumerate(stream):
            previous = timing(read, i * plan["analytical_interval_ns"], previous)
            snapshots.append(snapshot(read, model, writes))

    # A serialized service must admit one total order even for overlapping
    # reads on different sessions. Equal totals imply identical prefixes.
    earliest, prior = 0, [0] * len(writes)
    for _, low, high, prefixes in sorted(snapshots):
        earliest = max(earliest, low)
        require(earliest <= high and all(a <= b for a, b in zip(prior, prefixes)),
                "impossible snapshot order")
        prior = prefixes


def distribution(values):
    ordered = sorted(values)
    return dict(max_ns=ordered[-1], **{f"p{p}_ns": ordered[(len(ordered) * p - 1) // denominator]
                                      for p, denominator in ((50, 100), (95, 100), (99, 100), (999, 1000))})


def metrics(items):
    return dict(count=len(items),
                queue=distribution([s["send_ns"] - s["scheduled_ns"] for s in items]),
                send_to_reply=distribution([s["reply_ns"] - s["send_ns"] for s in items]),
                scheduled_to_reply=distribution([s["reply_ns"] - s["scheduled_ns"] for s in items]))


def summarize(run, plan, affinity):
    require(same(run["workload"], plan), "workload mismatch")
    latency.check_masks(run["masks"], affinity)
    require(len(run["masks"]["client"]) >= plan["writers"] + plan["analytical_sessions"], "client masks")
    samples = run["samples"]
    audit(plan, samples, run["final_groups"])
    streams = {role: [item for stream in samples[role] for item in stream] for role in ("write", "analytical")}
    checks = samples["verify"]
    if checks:
        streams.update(verify_group=checks, verify_point=[check["point"] for check in checks])
    # Sweep half-open request intervals, excluding every dispatch gap.
    events = []
    for role, items in streams.items():
        for item in items:
            events.extend([(item["send_ns"], 1, role), (item["reply_ns"], -1, role)])
    active = dict.fromkeys(streams, 0)
    peak = peak_writers = overlap = previous = 0
    for time, delta, role in sorted(events):
        if active["write"] and active["analytical"]:
            overlap += time - previous
        active[role] += delta
        peak = max(peak, sum(active.values()))
        peak_writers = max(peak_writers, active["write"])
        previous = time
    require(not checks or overlap > 0, "no analytical overlap")
    last_ack = max(item["reply_ns"] for item in streams["write"])
    summary = dict(elapsed_ns=previous, peak_outstanding=peak, peak_writers=peak_writers,
                   analytical_write_overlap_ns=overlap, last_ack_ns=last_ack,
                   writes_per_second=len(streams["write"]) * 1_000_000_000 / last_ack,
                   **{role: metrics(items) for role, items in streams.items() if items})
    if checks:
        summary["ack_to_verified"] = distribution([s["point"]["reply_ns"] - s["scheduled_ns"] for s in checks])
    return summary


def replay(receipt):
    require(same(receipt["metadata"], htap.CB_METADATA), "service metadata")
    for field in ("revision", "compiler_sha"):
        require(re.fullmatch("[0-9a-f]{40}", receipt[field]), field)
    for field in ("run_id", "run_attempt"):
        require(re.fullmatch("[0-9]+", receipt[field]), field)
    affinity = receipt["affinity"]
    latency.describe_placement(affinity)
    profile, clients = receipt["profile"], receipt["clients"]
    require(profile in PROFILES and clients and same(clients, [n for n in CLIENTS if n in clients]),
            "scale profile")
    require(set(receipt["runs"]) == set(map(str, clients)), "missing scale")
    results = {}
    for n in clients:
        pair = receipt["runs"][str(n)]
        require(set(pair) == {"baseline", "mixed"}, "missing control")
        results[str(n)] = {name: summarize(run, workload(profile, n, name == "mixed"), affinity)
                           for name, run in pair.items()}
    require(same(results, receipt["summary"]), "summary mismatch")
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--replay", type=Path)
    parser.add_argument("--compiler", type=Path)
    parser.add_argument("--program", type=Path)
    parser.add_argument("--profile", choices=PROFILES)
    parser.add_argument("--clients", nargs="+", type=int, choices=CLIENTS, default=list(CLIENTS))
    parser.add_argument("--output", type=Path)
    parser.add_argument("--revision")
    parser.add_argument("--compiler-sha")
    args = parser.parse_args()
    if args.replay:
        print(json.dumps(replay(json.loads(args.replay.read_text())), indent=2))
        return
    if not all((args.compiler, args.program, args.profile, args.output, args.revision, args.compiler_sha)):
        parser.error("collection requires --compiler --program --profile --output --revision --compiler-sha")
    affinity = latency.placement()
    runs, summary = {}, {}
    with latency.pinned(affinity):
        for clients in sorted(set(args.clients)):
            pair, stats = {}, {}
            for name in ("baseline", "mixed"):
                run = trial(args, clients, name == "mixed")
                stats[name] = summarize(run, run["workload"], affinity)
                pair[name] = run
            runs[str(clients)] = pair
            summary[str(clients)] = stats
    receipt = dict(metadata=htap.CB_METADATA, revision=args.revision, compiler_sha=args.compiler_sha,
                   run_id=os.getenv("GITHUB_RUN_ID", "0"), run_attempt=os.getenv("GITHUB_RUN_ATTEMPT", "0"),
                   profile=args.profile, clients=sorted(set(args.clients)), affinity=affinity,
                   platform=platform.platform(), python=platform.python_version(), runs=runs, summary=summary)
    print(json.dumps(replay(receipt), indent=2))
    args.output.write_text(json.dumps(receipt) + "\n")


if __name__ == "__main__":
    main()
