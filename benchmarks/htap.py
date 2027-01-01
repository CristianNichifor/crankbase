# SPDX-License-Identifier: Apache-2.0
"""Bounded concurrent current-state SQL trial. Timings include client adapter work."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
import json
import os
from pathlib import Path
import re
import socket
from tempfile import TemporaryDirectory
from threading import Barrier
from time import perf_counter_ns, sleep

import htap_resources as resources
import test_pg_current as wire


PROFILES = {"smoke": (64, 16), "hosted": (4096, 128)}
ENGINES = ("crankbase", "postgres", "clickhouse")
GROUP_SQL = "SELECT c2,SUM(c1) FROM data GROUP BY c2"
CB_METADATA = dict(service="pg_indexed", transport="loopback pgwire simple Query",
                   durability="service durable ACK, no crash injection",
                   scope="single node, fixed grant, 4096 live keys, 65536 mutations")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def workload(profile):
    keys, count = PROFILES[profile]
    return dict(keys=keys, groups=32, columns=1500, writes_per_stream=count,
                analytical_reads=count // 2, analytical_sql=GROUP_SQL,
                write_interval_ns=5_000_000, analytical_interval_ns=10_000_000,
                schedule="fixed deadlines, one outstanding per session, no drops",
                verify="own last key, grouped SUM then c1 and c2 on another session scheduled at ACK",
                timing="send is adapter entry, reply includes decoding, overlap is client-side",
                scope="single trial, excludes setup and final audit, no durability parity claim")


def fixture(profile):
    return [(key, 1, key % 32) for key in range(PROFILES[profile][0])]


def changes(profile, verify):
    keys, count = PROFILES[profile]
    for i in range(count):
        if verify:
            yield keys - 1, i + 1, 16 + i % 16
        else:
            # Cycle over half the keys, keeping the other half's groups disjoint.
            version, slot = divmod(i, keys // 2)
            yield (slot // 16) * 32 + slot % 16, version + 1, (slot + version + 1) % 16


class Native:
    def __init__(self, peer):
        self.peer = peer
        peer.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        require(wire.startup(peer)[0] == (b"R", bytes(4)), "startup failed")

    def execute(self, sql, command=None):
        descriptions, data, commands = wire.rows(wire.query(self.peer, sql))
        require(commands == [command or f"SELECT {len(data)}"] and
                len(descriptions) == int(command is None), f"unexpected response to {sql}")
        return [tuple(map(int, row)) for row in data]

    def update(self, key, version, group):
        self.execute(f"UPDATE data SET c2={group} WHERE c0={key} AND c1={version}", "UPDATE 1")

    def read(self, key):
        def scalar(column):
            [(value,)] = self.execute(f"SELECT {column} FROM data WHERE c0={key}")
            return value
        return scalar("c1"), scalar("c2")

    def groups(self):
        return self.execute(GROUP_SQL)


@contextmanager
def service(args):
    rows = fixture(args.profile)
    if args.engine != "crankbase":
        import htap_peers
        metadata = htap_peers.metadata(args.engine)
        footprint = resources.Footprint(args.engine, metadata["version"])
        with htap_peers.serve(args.engine, rows, footprint) as connect:
            yield connect, metadata, footprint.values
        return

    from resident import serve
    footprint = resources.Footprint(args.engine, args.revision)
    with TemporaryDirectory() as directory:
        root = Path(directory)
        (root / "store").mkdir()
        processes = []
        with serve(args.compiler, args.program.resolve(), root, places=8,
                   on_start=processes.append) as (peer, _):
            seed = Native(peer)
            footprint.empty(root / 'store', processes[0].pid)
            for key, version, group in rows:
                seed.execute(f"INSERT INTO data (c0,c1,c2) VALUES ({key},{version},{group})",
                             "INSERT 0 1")

            @contextmanager
            def connect():
                with socket.create_connection(peer.getpeername(), timeout=30) as session:
                    yield Native(session)

            footprint.snapshot("before")
            yield connect, CB_METADATA, footprint.values
            footprint.snapshot("after")


def grouped(session):
    # PostgreSQL SUM(bigint) is numeric. Reject any fractional value before conversion.
    result = []
    for group, total in session.groups():
        require(int(total) == total, "nonintegral group sum")
        result.append([group, int(total)])
    return sorted(result)


def measure(profile, connect, backend_peaks=None):
    plan = workload(profile)
    samples = {name: [] for name in ("write", "verify_write", "verify_read", "analytical")}
    epoch = []

    def start():
        epoch.append(perf_counter_ns() + 10_000_000)

    ready = Barrier(3, action=start, timeout=60)

    def invoke(name, due, function, *args):
        remaining = due + epoch[0] - perf_counter_ns()
        if remaining > 0:
            sleep(remaining / 1e9)
        begin = perf_counter_ns() - epoch[0]
        result = function(*args)
        end = perf_counter_ns() - epoch[0]
        sample = dict(scheduled_ns=due, send_ns=begin, reply_ns=end)
        samples[name].append(sample)
        return sample, result

    def verify_after_ack(reader, key):
        return grouped(reader), reader.read(key)

    @contextmanager
    def workload_session(name):
        with connect() as db:
            yield db
            if backend_peaks is not None:
                backend_peaks[name] = resources.peak_kib(db.conn.info.backend_pid)

    def stream(name):
        verify = name == "verify_write"
        check = workload_session("verify_read") if verify else nullcontext()
        with workload_session(name) as session, check as reader:
            ready.wait()
            if name == "analytical":
                for i in range(plan["analytical_reads"]):
                    sample, data = invoke(name, i * plan["analytical_interval_ns"], grouped, session)
                    sample["groups"] = data
                return
            for i, change in enumerate(changes(profile, verify)):
                sample, _ = invoke(name, i * plan["write_interval_ns"], session.update, *change)
                if verify:
                    read, (groups, pair) = invoke("verify_read", sample["reply_ns"],
                                                  verify_after_ack, reader, change[0])
                    read["groups"] = groups
                    read["observed"] = list(pair)
                    require(read["observed"] == [change[1] + 1, change[2]], "stale immediate read")
                sample["change"] = list(change)

    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(stream, name) for name in ("write", "verify_write", "analytical")]
        for future in futures:
            future.result()
    with connect() as session:
        return samples, grouped(session)


def prefixes(profile, verify):
    # Every acknowledged change adds exactly one to its half's SUM(c1).
    # Thus an observed half-total identifies a unique prefix of that writer.
    state = {k: (v, g) for k, v, g in fixture(profile) if (g >= 16) == verify}
    totals = [0] * 16
    for version, group in state.values():
        totals[group % 16] += version
    result = [totals.copy()]
    for key, version, group in changes(profile, verify):
        old_version, old_group = state[key]
        require(old_version == version, "broken fixture")
        totals[old_group % 16] -= version
        totals[group % 16] += version + 1
        state[key] = (version + 1, group)
        result.append(totals.copy())
    return result


def same(left, right):
    return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)


def check_groups(profile, samples, final):
    histories = [prefixes(profile, v) for v in (False, True)]
    streams = [samples["write"], samples["verify_write"]]
    # Each session issues requests in order. Interleaved sessions can
    # observe different valid prefixes when their intervals overlap.
    for stream in ("analytical", "verify_read"):
        previous = [0, 0]
        for index, read in enumerate(samples[stream]):
            verify_snapshot(stream, index, read, histories, streams, previous)
    require(same(final, list(enumerate(histories[0][-1] + histories[1][-1]))), "final audit")


def verify_snapshot(stream, index, read, histories, streams, previous):
    low, high = read["send_ns"], read["reply_ns"]
    values = [value for _, value in read["groups"]]
    for lane, (history, writes) in enumerate(zip(histories, streams)):
        half = values[lane * 16:lane * 16 + 16]
        prefix = sum(half) - sum(history[0])
        require(type(prefix) is int and previous[lane] <= prefix < len(history)
                and same(history[prefix], half), "invalid grouped snapshot")
        if stream == "verify_read" and lane == 1:
            require(prefix == index + 1, "stale post-ACK grouped snapshot")
        previous[lane] = prefix
        # A common instant must be possible for both streams' prefixes.
        if prefix:
            low = max(low, writes[prefix - 1]["send_ns"])
        if prefix < len(writes):
            high = min(high, writes[prefix]["reply_ns"])
    require(low <= high and same(read["groups"], list(enumerate(values)))
            and len(values) == 32, "impossible grouped snapshot")


def distribution(values):
    ordered = sorted(values)
    return dict(max_ns=ordered[-1], **{f"p{p}_ns": ordered[(len(ordered) * p - 1) // 100]
                                      for p in (50, 95, 99)})


def summarize(profile, samples, final):
    plan = workload(profile)
    require(set(samples) == {"write", "verify_write", "verify_read", "analytical"}, "streams")
    summary = {}
    for name, items in samples.items():
        count = plan["analytical_reads" if name == "analytical" else "writes_per_stream"]
        require(len(items) == count, "missing samples")
        previous = 0
        for i, item in enumerate(items):
            due = i * plan["analytical_interval_ns" if name == "analytical" else "write_interval_ns"]
            if name == "verify_read":
                due = samples["verify_write"][i]["reply_ns"]
            if name == "verify_write" and i:
                previous = samples["verify_read"][i - 1]["reply_ns"]
            scheduled, sent, reply = (item[key] for key in ("scheduled_ns", "send_ns", "reply_ns"))
            require(all(type(n) is int for n in (scheduled, sent, reply))
                    and scheduled == due and max(previous, due) <= sent < reply, "sample timing")
            previous = reply
        summary[name] = dict(count=count)
        for metric, first, last in (("send_to_reply", "send_ns", "reply_ns"),
                                    ("scheduled_to_reply", "scheduled_ns", "reply_ns"),
                                    ("dispatch_lag", "scheduled_ns", "send_ns")):
            summary[name][metric] = distribution([item[last] - item[first] for item in items])

    for name in ("write", "verify_write"):
        for i, change in enumerate(changes(profile, name == "verify_write")):
            require(same(samples[name][i]["change"], change), "unexpected mutation")
            if name == "verify_write":
                require(same(samples["verify_read"][i]["observed"], [change[1] + 1, change[2]]),
                        "stale immediate read")
    check_groups(profile, samples, final)

    # Count intersections of actual request intervals, excluding all idle gaps.
    overlap = 0
    hits = 0
    verifier = samples["verify_write"] + samples["verify_read"]
    for read in samples["analytical"]:
        before = overlap
        for write in samples["write"]:
            start = max(read["send_ns"], write["send_ns"])
            stop = min(read["reply_ns"], write["reply_ns"])
            if start < stop:
                for check in verifier:
                    overlap += max(0, min(stop, check["reply_ns"]) - max(start, check["send_ns"]))
        hits += overlap > before
    require(hits > 0, "no concurrent requests")
    return dict(summary, triple_overlap_ns=overlap, overlapping_analytical=hits,
                elapsed_ns=max(items[-1]["reply_ns"] for items in samples.values()),
                verified=len(samples["verify_read"]))


def replay(receipt):
    require(receipt["engine"] in ENGINES and receipt["profile"] in PROFILES, "identity")
    for field in ("revision", "compiler_sha"):
        require(re.fullmatch("[0-9a-f]{40}", receipt[field]), field)
    for field in ("run_id", "run_attempt"):
        require(re.fullmatch("[0-9]+", receipt[field]), field)
    require(isinstance(receipt["metadata"], dict) and receipt["metadata"], "metadata")
    if receipt["engine"] == "crankbase":
        require(same(receipt["metadata"], CB_METADATA), "service metadata")
    profile = receipt["profile"]
    require(same(receipt["workload"], workload(profile)), "workload mismatch")
    result = summarize(profile, receipt["samples"], receipt["final_groups"])
    require(same(receipt["summary"], result), "summary mismatch")
    if "resources" in receipt:
        resources.validate(receipt, result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--replay", type=Path)
    parser.add_argument("--compiler", type=Path)
    parser.add_argument("--program", type=Path)
    parser.add_argument("--engine", choices=ENGINES)
    parser.add_argument("--profile", choices=PROFILES)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--revision")
    parser.add_argument("--compiler-sha")
    args = parser.parse_args()
    if args.replay:
        print(json.dumps(replay(json.loads(args.replay.read_text())), indent=2))
        return
    if not all((args.engine, args.profile, args.output, args.revision, args.compiler_sha)):
        parser.error("collection requires --engine --profile --output --revision --compiler-sha")
    if args.engine == "crankbase" and not (args.program and args.compiler):
        parser.error("crankbase requires --compiler and --program")
    with service(args) as (connect, metadata, footprint):
        peaks = footprint["backend_peaks_kib"] if args.engine == "postgres" else None
        samples, final = measure(args.profile, connect, peaks)
    summary = summarize(args.profile, samples, final)
    footprint.update(resources.throughput(summary))
    receipt = dict(engine=args.engine, revision=args.revision, compiler_sha=args.compiler_sha,
                   run_id=os.getenv("GITHUB_RUN_ID", "0"), run_attempt=os.getenv("GITHUB_RUN_ATTEMPT", "0"),
                   profile=args.profile, workload=workload(args.profile), metadata=metadata,
                   samples=samples, final_groups=final, summary=summary, resources=footprint)
    print(json.dumps(replay(receipt), indent=2))
    args.output.write_text(json.dumps(receipt, indent=2) + "\n")


if __name__ == "__main__":
    main()
