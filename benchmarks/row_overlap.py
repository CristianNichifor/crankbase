# SPDX-License-Identifier: Apache-2.0
"""Race historical Row lookups against durable publication of four-frame groups."""

from concurrent.futures import ThreadPoolExecutor
import subprocess
from threading import Event
from time import perf_counter_ns

from session import TIMEOUT, exchange, stop_session, verify_store
from session_summary import ms, timing_stats
from test_row import expected_output, make_batches, word
from writers import FRAMES, row_store

KEY = 7
GROUP = 4


def history():
    # Every other group ends with a tombstone. All updates touch the same key.
    return [[(KEY, 0 if i % 8 == 0 else i * 7, i % 8 == 0)] for i in range(1, FRAMES + 1)]


def snapshot(previous):
    # Alternate the first historical value with a recent visible deletion.
    return previous if previous % 8 == 0 else 1


def query(reader, work, sequence):
    result = subprocess.run([reader], cwd=work, input=word(KEY) + word(sequence),
                            capture_output=True, check=True, timeout=TIMEOUT)
    return result.stdout.decode("ascii")


def collect(work, bins):
    frames = make_batches(history())
    reader = bins["rowreader"]
    start = perf_counter_ns()

    def commit(end):
        payload = b"".join(frames[end - GROUP:end])
        begin = perf_counter_ns() - start
        _, ack = exchange(writer, payload)
        done = perf_counter_ns() - start
        if ack != end:
            raise ValueError("unexpected durable sequence")
        return {"start_ns": begin, "end_ns": done, "ack": ack}

    def lookup(sequence, started):
        begin = perf_counter_ns() - start
        started.set()
        output = query(reader, work, sequence)
        return {"start_ns": begin, "end_ns": perf_counter_ns() - start,
                "snapshot": sequence, "output": output}

    pairs = []
    with subprocess.Popen([bins["session"]], cwd=work, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, bufsize=0) as writer:
        try:
            first = commit(GROUP)
            with ThreadPoolExecutor(max_workers=1) as pool:
                for previous in range(GROUP, FRAMES, GROUP):
                    started = Event()
                    read = pool.submit(lookup, snapshot(previous), started)
                    if not started.wait(TIMEOUT):
                        raise TimeoutError("reader task did not start")
                    write = commit(previous + GROUP)
                    pairs.append({"write": write, "read": read.result()})
            stop_session(writer)
        finally:
            if writer.poll() is None:
                writer.kill()

    data = {"first": first, "pairs": pairs, "store": verify_store(work, frames, FRAMES),
            "reopened": [query(reader, work, seq) for seq in (1, FRAMES - 1, FRAMES)]}
    render(data)
    return data


def duration(sample, after):
    start, end = sample["start_ns"], sample["end_ns"]
    if type(start) is not int or type(end) is not int or not after <= start < end:
        raise ValueError("invalid or out-of-order Row interval")
    return end - start


def render(data):
    batches = history()
    if data["store"] != row_store(make_batches(batches)):
        raise ValueError("Row overlap store differs from expected WAL and manifest")
    first = data["first"]
    duration(first, 0)
    if type(first["ack"]) is not int or first["ack"] != GROUP or len(data["pairs"]) != FRAMES // GROUP - 1:
        raise ValueError("wrong initial group or number of Row pairs")
    after = first["end_ns"]
    reads, writes = [], []
    overlapping = old = 0
    for previous, pair in zip(range(GROUP, FRAMES, GROUP), data["pairs"], strict=True):
        read, write = pair["read"], pair["write"]
        reads.append(duration(read, after))
        writes.append(duration(write, read["start_ns"]))
        after = max(write["end_ns"], read["end_ns"])
        overlapping += write["start_ns"] < read["end_ns"]
        end = previous + GROUP
        if type(write["ack"]) is not int or write["ack"] != end:
            raise ValueError("incorrect Row group acknowledgement")
        seq = snapshot(previous)
        if type(read["snapshot"]) is not int or read["snapshot"] != seq:
            raise ValueError("incorrect historical snapshot")
        before = expected_output(batches[:previous], KEY, seq).decode()
        published = expected_output(batches[:end], KEY, seq).decode()
        if read["output"] == before:
            old += 1
        elif read["output"] != published or read["end_ns"] <= write["start_ns"]:
            raise ValueError("reader saw a partial, impossible or incorrect Row snapshot")
    if data["reopened"] != [expected_output(batches, KEY, seq).decode() for seq in (1, FRAMES - 1, FRAMES)]:
        raise ValueError("incorrect Row result after closing the writer")

    lines = ["## Historical Row reads during publication", "",
             f"{overlapping} of {len(reads)} paired client intervals overlapped. Readers observed "
             f"{old} prior and {len(reads) - old} newly published heads. All historical values, "
             "deletions, reopened answers and final file hashes matched the model.", "",
             "| Operation | Samples | p50 ms | p95 ms | Max ms |",
             "| --- | ---: | ---: | ---: | ---: |"]
    for name, samples in (("Fresh reader", reads), ("Four-frame durable group", writes)):
        stats = timing_stats(samples)
        lines.append(f"| {name} | {stats['count']} | {ms(stats['p50_ns'])} | "
                     f"{ms(stats['p95_ns'])} | {ms(stats['max_ns'])} |")
    lines += ["", "One persistent writer updates a single key. The initial group is excluded. "
              "Each reader starts a new process and requests an already acknowledged sequence. "
              "Client intervals include scheduling and process or pipe overhead. Overlap does not "
              "establish simultaneous disk I/O. This run exercises WAL publication without checkpoints."]
    return "\n".join(lines)
