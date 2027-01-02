# SPDX-License-Identifier: Apache-2.0
"""Collect and replay a bounded wide SQL trial with concurrent CBJ2 exports on Linux."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
import os
from pathlib import Path
from queue import Queue
import re
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic_ns, sleep

import generation_io as io
from htap import Native, distribution, require, same
from test_updates import connect


MODES = ("writer", "reader", "mixed", "mixed_export")
SPAN = 8
WRITES = 96
READS = WRITES * 2
STEP = 1_000_000
GROUP = "SELECT c890,SUM(c1499) FROM data GROUP BY c890"
PLAN = dict(columns=1500, keys=4, generation_rows=SPAN, writes=WRITES, analytical_reads=READS,
            write_interval_ns=2 * STEP, read_interval_ns=STEP, analytical_sql=GROUP,
            schedule="fixed deadlines per session, no drops, verification due at ACK",
            storage="pg_wide and export_generation with generation_io.c, loopback, Linux",
            timing="CLOCK_MONOTONIC, client invocation through decoded reply, setup and audit excluded")


def change(i):
    return f"UPDATE data SET c1420={1000-i},c1499={30+i} WHERE c0=3 AND c1={i}"


def groups(i):
    # The unchanged rows contribute 0 + 20 to group 0 and 10 to group 1.
    return [[0, 20], [1, 40 + i]]


def observe(session):
    return [list(row) for row in session.execute(GROUP)]


def verify(session):
    # No LSN fence: the first SELECT must already see the committed mutation.
    values = []
    for column in (1499, 1420, 1):
        [(value,)] = session.execute(f"SELECT c{column} FROM data WHERE c0=3")
        values.append(value)
    return dict(values=values, groups=observe(session))


def expected(i):
    return dict(values=[30 + i, 1000 - i, 1 + i], groups=groups(i))


def seed(writer):
    for key in range(4):
        writer.execute("INSERT INTO data (c0,c1,c890,c1420,c1499) "
                       f"VALUES ({key},1,{key % 2},1000,{10 * key})", "INSERT 0 1")


def export_one(program, root, generation):
    result = subprocess.run([program], cwd=root, capture_output=True, check=True, timeout=60)
    require(result.stdout == f"{generation}\n".encode(), "unexpected export sequence")
    require((root / f"store/m{generation:016x}").is_file() and
            not (root / f"store/j{generation:016x}").exists(), "missing publication or reclaim")
    return io.parse(result.stderr)


def run(mode, compiler, build, exporter):
    from resident import serve
    samples = dict(write=[], verify=[], analytical=[], export=[])
    pending = Queue()

    def invoke(lane, due, function, *args):
        remaining = due - monotonic_ns()
        if remaining > 0:
            sleep(remaining / 1e9)
        start = monotonic_ns()
        answer = function(*args)
        sample = dict(due_ns=due, start_ns=start, end_ns=monotonic_ns(), result=answer)
        samples[lane].append(sample)
        return sample

    def analytical():
        for i in range(READS):
            invoke("analytical", epoch + STEP * i, observe, reader)

    def publish():
        while (item := pending.get()) is not None:
            gen, due = item
            invoke("export", due, export_one, exporter, root, gen)["generation"] = gen

    def write():
        try:
            for i in range(1, WRITES + 1):
                sql = change(i)
                sample = invoke("write", epoch + 2 * STEP * (i - 1), writer.execute, sql, "UPDATE 1")
                sample["sql"] = sql
                if mode == "mixed_export" and (i + 4) % SPAN == 0:
                    pending.put(((i + 4) // SPAN, sample["end_ns"]))
                check = invoke("verify", sample["end_ns"], verify, verifier)
                require(check["result"] == expected(i), "stale immediate read")
        finally:
            pending.put(None)

    with TemporaryDirectory() as path, ExitStack() as stack:
        root = Path(path)
        (root / "store").mkdir()
        peer, _ = stack.enter_context(serve(compiler, build / "pg_wide/program", root))
        writer = Native(peer)
        verifier = Native(stack.enter_context(connect(peer)))
        reader = Native(stack.enter_context(connect(peer)))
        seed(writer)
        require(verify(verifier) == expected(0), "fixture mismatch")
        with ThreadPoolExecutor(max_workers=2) as pool:
            epoch = monotonic_ns() + 10_000_000
            workers = []
            if mode != "writer":
                workers.append(pool.submit(analytical))
            if mode == "mixed_export":
                workers.append(pool.submit(publish))
            if mode != "reader":
                write()
            for worker in workers:
                worker.result()
        final = verify(verifier)
        [(high,)] = verifier.execute("SELECT crank_lsn()")
    return dict(epoch_ns=epoch, samples=samples, final=final, lsn=high)


def timings(items, deadlines):
    require(len(items) == len(deadlines), "missing samples")
    previous = 0
    for sample, due in zip(items, deadlines):
        scheduled, start, end = (sample[k] for k in ("due_ns", "start_ns", "end_ns"))
        require(all(type(n) is int for n in (scheduled, start, end)) and
                scheduled == due and max(previous, due) <= start < end, "invalid schedule")
        previous = end
    if not items:
        return dict(count=0)
    return dict(count=len(items),
                scheduled=distribution(s["end_ns"] - s["due_ns"] for s in items),
                service=distribution(s["end_ns"] - s["start_ns"] for s in items),
                lag=distribution(s["start_ns"] - s["due_ns"] for s in items))


def hits(items, start, end):
    return sum(s["start_ns"] < end and start < s["end_ns"] for s in items)


def check_exports(exports, writes, reads):
    concurrent = 0
    for gen, sample in enumerate(exports, 1):
        trace = sample["result"]
        require(same(sample["generation"], gen) and
                sample["start_ns"] <= trace["start_ns"] < trace["end_ns"] <= sample["end_ns"],
                "export generation or lifetime")
        events = io.validate(trace)
        io.verify_export(events, SPAN)
        # Exclude launcher, prior-generation replay and teardown. This is the
        # publication interval, not a claim that all time was spent in syscalls.
        first = next(e[0] for e in events if e[-1] == io.WRITE)
        last = max(e[1] for e in events if e[-1] == io.FILE)
        if hits(writes, first, last) and hits(reads, first, last):
            concurrent += 1
    require(not exports or concurrent >= 2, "no repeated concurrent publication")
    return concurrent


def summarize(mode, trial):
    epoch = trial["epoch_ns"]
    require(type(epoch) is int and epoch > 0, "invalid epoch")
    samples = trial["samples"]
    require(set(samples) == {"write", "verify", "analytical", "export"}, "unknown stream")
    writes, checks, reads, exports = (samples[k] for k in ("write", "verify", "analytical", "export"))
    count = 0 if mode == "reader" else WRITES
    nreads = 0 if mode == "writer" else READS
    result = dict(write=timings(writes, [epoch + i * STEP * 2 for i in range(count)]),
                  verify=timings(checks, [w["end_ns"] for w in writes]),
                  analytical=timings(reads, [epoch + i * STEP for i in range(nreads)]),
                  export=timings(exports, [w["end_ns"] for w in writes[3::SPAN]]
                                 if mode == "mixed_export" else []))
    for i, (w, check) in enumerate(zip(writes, checks), 1):
        require(w["sql"] == change(i) and w["result"] == [], "wrong mutation")
        require(same(check["result"], expected(i)), "stale immediate read")
        if i < count:
            require(check["end_ns"] <= writes[i]["start_ns"], "write before verification")
    previous = 0
    for read in reads:
        # The second SUM uniquely identifies a committed prefix. Its mutation
        # must have started and its successor cannot have finished before dispatch.
        data = read["result"]
        require(isinstance(data, list) and len(data) == 2 and
                all(isinstance(row, list) and len(row) == 2 and
                    all(type(x) is int for x in row) for row in data), "invalid grouped result")
        prefix = data[1][1] - 40
        require(previous <= prefix <= count and same(data, groups(prefix)),
                "invalid grouped result")
        require((prefix == 0 or writes[prefix-1]["start_ns"] <= read["end_ns"]) and
                (prefix == count or writes[prefix]["end_ns"] >= read["start_ns"]),
                "impossible grouped prefix")
        previous = prefix
    require(same(trial["final"], expected(count)) and same(trial["lsn"], 4 + count), "final audit")
    result["overlapping_reads"] = sum(bool(hits(writes, r["start_ns"], r["end_ns"])) for r in reads)
    require(not (writes and reads) or result["overlapping_reads"], "no concurrent SQL requests")
    result["overlapping_exports"] = check_exports(exports, writes, reads)
    return result


def replay(receipt):
    for key in ("revision", "compiler_sha"):
        require(re.fullmatch("[0-9a-f]{40}", receipt[key]), key)
    for key in ("run_id", "run_attempt"):
        require(re.fullmatch("[1-9][0-9]*", receipt[key]), key)
    require(same(receipt["plan"], PLAN) and set(receipt["runs"]) == set(MODES), "workload mismatch")
    summary = {mode: summarize(mode, receipt["runs"][mode]) for mode in MODES}
    require(same(summary, receipt["summary"]), "summary mismatch")
    return summary


def report(receipt):
    summary = replay(receipt)
    lines = ["## Wide SQL and CBJ2 export interference", "",
             f"Run {receipt['run_id']} attempt {receipt['run_attempt']}, engine `{receipt['revision']}`, "
             f"compiler `{receipt['compiler_sha']}`.", "",
             "One Linux loopback trial per mode with four live keys, 1,500 columns and eight-row generations. "
             "Every writer includes a separate verification session. It reads both updated columns, the version "
             "and grouped sums immediately after each ACK. The reader runs additional grouped sums.", "",
             "Latencies in microseconds include client dispatch delay from scheduled arrival to decoded reply. "
             "The export clock starts at the seal ACK and includes queueing and process startup. "
             "Writes are due every 2 ms and background reads every 1 ms. Each stream retains late requests.", "",
             "| Mode | Stream | Samples | p50 | p95 | p99 | Max | p99 dispatch lag |",
             "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for mode in MODES:
        for lane in ("write", "verify", "analytical", "export"):
            stream = summary[mode][lane]
            if stream["count"]:
                times = [stream["scheduled"][k] for k in ("p50_ns", "p95_ns", "p99_ns", "max_ns")]
                times.append(stream["lag"]["p99_ns"])
                lines.append(f"| {mode} | {lane} | {stream['count']} | " +
                             " | ".join(f"{n / 1000:.2f}" for n in times) + " |")
    export = summary["mixed_export"]
    lines += ["", f"Grouped requests overlapping a write at the client numbered "
              f"{summary['mixed']['overlapping_reads']} in mixed and {export['overlapping_reads']} with export. "
              f"During {export['overlapping_exports']} of {export['export']['count']} exports, both request types "
              "intersected the interval from first PAX write through manifest sync. This includes gaps between "
              "system calls. Results describe this short fixture only."]
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("compiler", "build", "replay", "output", "report"):
        parser.add_argument("--" + key, type=Path)
    parser.add_argument("--revision")
    parser.add_argument("--compiler-sha")
    args = parser.parse_args()
    if args.replay:
        receipt = json.loads(args.replay.read_text())
        if "GITHUB_RUN_ID" in os.environ:
            require(receipt["run_id"] == os.environ["GITHUB_RUN_ID"] and
                    receipt["run_attempt"] == os.environ["GITHUB_RUN_ATTEMPT"], "workflow identity mismatch")
        if args.revision:
            require(receipt["revision"] == args.revision, "engine revision mismatch")
        if args.compiler_sha:
            require(receipt["compiler_sha"] == args.compiler_sha, "compiler revision mismatch")
    else:
        if not all((args.compiler, args.build, args.output, args.revision, args.compiler_sha)):
            parser.error("collection needs --compiler --build --output --revision --compiler-sha")
        build = args.build.resolve()
        with TemporaryDirectory() as tmp:
            exporter = Path(tmp) / "exporter"
            subprocess.run(["clang", "-O2", build / "export_generation/module.c",
                            Path(__file__).with_name("generation_io.c"), "-Wl,--wrap=write",
                            "-Wl,--wrap=fsync", "-lm", "-o", exporter], check=True, timeout=120)
            runs = {m: run(m, args.compiler.resolve(), build, exporter) for m in MODES}
        receipt = dict(plan=PLAN, revision=args.revision, compiler_sha=args.compiler_sha,
                       run_id=os.environ["GITHUB_RUN_ID"], run_attempt=os.environ["GITHUB_RUN_ATTEMPT"],
                       runs=runs, summary={m: summarize(m, runs[m]) for m in MODES})
    text = report(receipt)
    if not args.replay:
        args.output.write_text(json.dumps(receipt, indent=2) + "\n")
    if args.report:
        args.report.write_text(text)
    print(text, end="")


if __name__ == "__main__":
    main()
