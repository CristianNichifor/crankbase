# SPDX-License-Identifier: Apache-2.0
"""Race two aggregate readers against one durable pg_live_runs writer."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Barrier
from time import perf_counter_ns

from column import revision
from summary import integer, require

KEYS = 8193
WARMUP = 244
ROUNDS = 24
READERS = ("sum", "count")


def key_at(n):
    return 1 + (n * 4096) % KEYS


def update(n):
    key = key_at(n)
    return f"UPDATE data SET c2={key+n} WHERE c0={key} AND c1=1"


def aggregate(name, n):
    expr = "SUM(c2) FROM data" if name == "sum" else "COUNT(*) FROM data WHERE c1>1"
    return f"SELECT {expr} AT LEAST LSN {KEYS+n}"


def expected(name, n):
    if name == "count":
        return n
    return KEYS * (KEYS + 1) // 2 + n * (n + 1) // 2


def request(peer, name, statement, barrier=None):
    from test_pg_current import cycle, packet, rows

    data = packet(b"Q", statement.encode("ascii") + b"\0")
    if barrier is not None:
        barrier.wait(timeout=15)
    start = perf_counter_ns()
    peer.sendall(data)
    sent = perf_counter_ns()
    messages = cycle(peer)
    end = perf_counter_ns()
    result = dict(start=start, sent=sent, end=end)
    tags = b"".join(tag for tag, _ in messages)
    desc, values, commands = rows(messages)
    if name == "write":
        require(tags == b"CZ" and commands == ["UPDATE 1"], "write was not acknowledged")
    else:
        require(tags == b"TDCZ" and desc == [[(name, 0, 0, 20, 8, -1, 0)]]
                and commands == ["SELECT 1"], f"unexpected {name} response")
        result["value"] = int(values[0][0])
    return result


READERS_BY_MODE = {"full": "pg_live_reader_full", "separate": "pg_live_reader",
                   "durable": "pg_durable_reader"}
MODES = ("shared", *READERS_BY_MODE)
ORDER = MODES + MODES[::-1]


def exercise(compiler, build, root, mode):
    from resident import serve
    from test_pg_current import one, startup
    from test_updates import connect
    from test_winner_runs import Replay

    store = root / "store"
    store.mkdir()
    replay = Replay()
    for key in range(1, KEYS + 1):
        replay.add(key, key)
    result = subprocess.run([build / "winner_index/program"], cwd=store, input=b"B" + replay.events,
                            capture_output=True, check=True, timeout=90)
    require(result.stdout == replay.status(), "wrong WINNERS base")
    subprocess.run([build / "live_runs_init/program"], cwd=root, check=True, timeout=60)
    service = build / ("pg_durable_runs" if mode == "durable" else "pg_live_runs") / "program"
    rounds = []
    with ExitStack() as stack:
        writer, _ = stack.enter_context(serve(compiler, service, root))
        startup(writer)
        if mode in READERS_BY_MODE:
            left, _ = stack.enter_context(serve(compiler, build / READERS_BY_MODE[mode] / "program", root))
        else:
            left = stack.enter_context(connect(writer))
        right = stack.enter_context(connect(left))
        for peer in (left, right):
            startup(peer)
        for n in range(1, WARMUP + 1):
            one(writer, update(n), None, None, "UPDATE 1")
        with ThreadPoolExecutor(max_workers=3) as pool:
            for n in range(WARMUP + 1, WARMUP + ROUNDS + 1):
                gate = Barrier(3)
                jobs = {"write": pool.submit(request, writer, "write", update(n), gate)}
                for peer, name in zip((left, right), READERS, strict=True):
                    jobs[name] = pool.submit(request, peer, name, aggregate(name, n - 1), gate)
                row = {name: job.result() for name, job in jobs.items()}
                # All three ReadyForQuery responses have arrived. Neither
                # reader can now see the pre-update image.
                row["fence"] = request(right, "sum", aggregate("sum", n))
                row["lsn"] = request(left, "crank_lsn", "SELECT crank_lsn()")
                rounds.append(row)
    require((store / "LIVE.S0").is_file(), "missing seal at change 257")
    # All modes reopen the writer to check the identical recovery contract.
    with serve(compiler, service, root) as (reader, _):
        startup(reader)
        restart = {name: request(reader, name, aggregate(name, n)) for name in READERS}
        restart["lsn"] = request(reader, "crank_lsn", "SELECT crank_lsn()")
        for i in range(1, n + 1):
            key = key_at(i)
            one(reader, f"SELECT c2 FROM data WHERE c0={key}", "c2", [str(key + i)], "SELECT 1")
    return dict(schema=1, mode=mode, keys=KEYS, warmup=WARMUP, rounds=rounds,
                restart=restart, restart_points=n)


def validate_time(item, earliest):
    start, sent, end = [integer(item[k], k) for k in ("start", "sent", "end")]
    require(earliest <= start <= sent <= end and end > start, "unordered request timestamps")
    return end - start


def validate_round(row, n, earliest):
    for name in ("write", *READERS):
        validate_time(row[name], earliest)
    write = row["write"]
    before = write["start"]
    after = write["end"]
    overlaps = []
    for name in READERS:
        read = row[name]
        value = integer(read["value"], name)
        # One pending write, with strictly increasing aggregate answers.
        # Intersect its possible visibility interval with both reads.
        if value == expected(name, n - 1):
            before = max(before, read["start"])
        elif value == expected(name, n):
            after = min(after, read["end"])
        else:
            raise ValueError(f"{name} outside the visibility interval at change {n}")
        overlaps.append(max(0, min(write["end"], read["end"]) - max(write["sent"], read["sent"])))
    require(before <= after, f"no common publication instant at change {n}")
    validate_time(row["fence"], max(row[k]["end"] for k in ("write", *READERS)))
    validate_time(row["lsn"], row["fence"]["end"])
    require(row["fence"]["value"] == expected("sum", n) and row["lsn"]["value"] == KEYS + n,
            f"post-acknowledgement state mismatch at change {n}")
    return overlaps


def diagnostics(data):
    require(data["schema"] == 1 and data["keys"] == KEYS and data["warmup"] == WARMUP
            and len(data["rounds"]) == ROUNDS, "unexpected live run fixture")
    earliest = 0
    overlaps = {name: [] for name in READERS}
    samples = {name: [] for name in ("write", *READERS, "fence")}
    for n, row in enumerate(data["rounds"], WARMUP + 1):
        durations = validate_round(row, n, earliest)
        for name, duration in zip(READERS, durations, strict=True):
            overlaps[name].append(duration)
        for name in samples:
            samples[name].append(row[name]["end"] - row[name]["start"])
        earliest = row["lsn"]["end"]
    for name in (*READERS, "lsn"):
        item = data["restart"][name]
        validate_time(item, earliest)
        require(item["value"] == (KEYS+n if name == "lsn" else expected(name, n)), "restart mismatch")
        earliest = item["end"]
    require(data["restart_points"] == n, "missing restart point checks")
    require(all(any(times) for times in overlaps.values()), "missing reader/writer overlap")
    return dict(overlap_ns=overlaps, latency_ns={name: dict(
        p50=sorted(times)[(len(times)-1)//2], max=max(times)) for name, times in samples.items()})


def render(data):
    require(data["schema"] == 3 and len(data["trials"]) == len(ORDER), "missing paired trials")
    lines = ["### Durable pgwire writes and concurrent aggregates", "",
             f"Each fresh store starts with {KEYS:,} keys and {WARMUP} setup writes. "
             f"Each trial checks {ROUNDS} races across change 257, {ROUNDS} post-ACK SUM and LSN pairs "
             f"and {WARMUP + ROUNDS} point reads after restart.", "",
             "| Trial | Listener | Write p50 / max | SUM p50 / max | COUNT p50 / max | "
             "Post-ACK SUM p50 / max | SUM / COUNT overlaps |",
             "|---:|---|---:|---:|---:|---:|---:|"]
    earliest = 0
    for i, (mode, trial) in enumerate(zip(ORDER, data["trials"], strict=True), 1):
        require(trial["mode"] == mode, "wrong listener order")
        stats = diagnostics(trial)
        require(trial["diagnostics"] == stats, "live run diagnostics disagree with trace")
        require(all(trial["rounds"][0][k]["start"] >= earliest for k in ("write", *READERS)),
                "trials overlap or are out of order")
        earliest = trial["restart"]["lsn"]["end"]
        cells = [str(i), mode]
        for values in stats["latency_ns"].values():
            cells.append(f"{values['p50']/1e6:.3f} / {values['max']/1e6:.3f}")
        cells.append(" · ".join(f"{sum(t > 0 for t in times)}/{ROUNDS}"
                               for times in stats["overlap_ns"].values()))
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines) + (
        "\n\nTimes in ms from send start through ReadyForQuery. Each reader shares the "
        "writer listener or uses a second process with the other reader. Full replays the overlay, "
        "separate refreshes it incrementally and durable replays a synced WAL prefix. "
        "Only durable changes the writer. Each process "
        "serializes its own statements. Overlap counts intersecting client intervals "
        "from completed send to ReadyForQuery. This short trial does not qualify "
        "sustained throughput, server parallelism or tail latency.\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("build", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    receipt = dict(schema=3, trials=[], engine=revision(Path(__file__).resolve().parents[1]),
                   compiler=revision(args.compiler.resolve()))
    for mode in ORDER:
        with TemporaryDirectory() as work:
            trial = exercise(args.compiler.resolve(), args.build.resolve(), Path(work), mode)
        trial["diagnostics"] = diagnostics(trial)
        receipt["trials"].append(trial)
    args.output.write_text(json.dumps(receipt, indent=2) + "\n")
    print(render(receipt))
