# SPDX-License-Identifier: Apache-2.0
"""Linux SIGKILL at torn Row group, wide WAL and checkpoint writes on disposable stores."""

from contextlib import ExitStack
from hashlib import sha256
import os
import select
import signal
import socket
import struct
import subprocess
from time import perf_counter_ns, sleep

from latency import worker_command
from resident import serve
from summary import require
from test_checkpoint_crashes import snapshot
from test_hybrid import batch, manifest as hot_manifest
from test_hybrid_server import packet, receive as wide_reply
from test_row import frame, word
from test_row_server import insert, manifest as row_manifest
from test_tcp_crashes import receive

CONFIRMED = 16
TOTAL = 32
BASELINE = 8
WIDTH = 1500


def digest(data):
    return sha256(data).hexdigest()


def request(wide, i):
    return packet(i) if wide else insert(i, 3 * i)


def exchange(peer, wide, first, last):
    replies = bytearray()
    for i in range(first, last + 1):
        peer.sendall(request(wide, i))
        response = word(wide_reply(peer)) if wide else receive(peer)
        require(response == word(i) * (1 if wide else 2), "unexpected insert acknowledgement")
        replies.extend(response)
    return bytes(replies)


def stopped(child):
    deadline = perf_counter_ns() + 10_000_000_000
    while perf_counter_ns() < deadline:
        event = os.waitid(os.P_PID, child.pid, os.WSTOPPED | os.WNOHANG)
        if event is not None:
            require(event.si_status == signal.SIGSTOP, "unexpected stop signal")
            return
        if child.poll() is not None:
            raise RuntimeError(f"gate child exited early with {child.returncode}")
        sleep(0.001)
    raise TimeoutError("child did not stop")


def gate_size(child):
    stopped(child)
    require(select.select([child.stderr], [], [], 1)[0], "no torn write notification")
    return struct.unpack("<Q", os.read(child.stderr.fileno(), 8))[0]


def run_worker(executable, store):
    return subprocess.check_output(worker_command(executable), cwd=store, timeout=15)


def stop_child(child):
    if child.poll() is None:
        child.kill()
    require(child.wait(timeout=10) == -signal.SIGKILL, "expected SIGKILL")
    child.stderr.close()


def burst(root, compiler, bins, wide):
    children = []
    worker = None
    killed = False
    result = {}
    store = root / "store"
    server = bins["hybridgate" if wide else "rowgate"]
    try:
        with serve(compiler, server, root, on_start=children.append, stderr=subprocess.PIPE) as (peer, _):
            child = children[0]
            try:
                with ExitStack() as stack:
                    if wide:
                        peers = [peer]
                        replies = exchange(peer, True, 1, BASELINE)
                        require(run_worker(bins["checkpoint"], store) == b"8\n", "initial checkpoint failed")
                        replies += exchange(peer, True, BASELINE + 1, CONFIRMED)
                        worker = subprocess.Popen(worker_command(bins["checkgate"]), cwd=store,
                                                  stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                        result["checkpoint_write_bytes"] = gate_size(worker)
                        # While replacement is unfinished, overload the writer with a full pipeline.
                        peer.sendall(b"".join(packet(i) for i in range(CONFIRMED + 1, TOTAL + 1)))
                    else:
                        peers = [peer]
                        for _ in range(3):
                            peers.append(stack.enter_context(socket.create_connection(peer.getpeername(), timeout=10)))
                        replies = b"".join(exchange(peers[i % 4], False, i, i)
                                           for i in range(1, CONFIRMED + 1))
                        # Ensure multiple complete requests enter the same readiness turn.
                        child.send_signal(signal.SIGSTOP)
                        stopped(child)
                        for n, client in enumerate(peers):
                            client.sendall(b"".join(request(False, i)
                                                    for i in range(CONFIRMED + 1 + n, TOTAL + 1, 4)))
                        child.send_signal(signal.SIGCONT)
                    result["wal_write_bytes"] = gate_size(child)
                    require(not select.select(peers, [], [], 0)[0], "unexpected reply to interrupted write")
                    result["ack_sha256"] = digest(replies)
                    start = perf_counter_ns()
                    child.kill()
                    if worker:
                        worker.kill()
                    stop_child(child)
                    if worker:
                        stop_child(worker)
                    killed = True
            finally:
                if not killed:
                    for process in (child, worker):
                        if process is not None:
                            if process.poll() is None:
                                process.kill()
                            process.wait(timeout=10)
                            process.stderr.close()
    except RuntimeError as error:
        if not killed or str(error) != "server exited with -9":
            raise
    require(killed, "missed controlled kill")
    result["reaped_ns"] = perf_counter_ns() - start
    return start, result


def files(store, name):
    return {suffix: digest((store / f"{name}.{suffix}").read_bytes()) for suffix in ("WAL", "MANIFEST")}


def recover(root, compiler, bins, wide):
    store = root / "store"
    store.mkdir(parents=True)
    name = "HYBRID" if wide else "ROW"
    start, data = burst(root, compiler, bins, wide)
    # Disposable test directory, both killed children have been reaped.
    (store / f"{name}.WRITER").unlink()
    if wide:
        (store / "HYBRID.CHECKPOINT.WRITER").unlink()
    wal = (store / f"{name}.WAL").read_bytes()
    data["wal_before_retry_bytes"] = len(wal)
    data["manifest_before_retry"] = digest((store / f"{name}.MANIFEST").read_bytes())
    data["prefix_sha256"] = digest(wal[:CONFIRMED * (12020 if wide else 80)])
    server = bins["hybridserver" if wide else "rowserver"]
    with serve(compiler, server, root) as (peer, _):
        first = exchange(peer, wide, CONFIRMED + 1, CONFIRMED + 1)
        data["rto_ns"] = perf_counter_ns() - start
        rest = exchange(peer, wide, CONFIRMED + 2, TOTAL)
        data["retry_sha256"] = digest(first + rest)
    data["reopened"] = files(store, name)
    if wide:
        data["original_snapshot"] = digest(run_worker(bins["restore"], store))
        data["hot_rows"] = digest(run_worker(bins["hotreader"], store))
        require(run_worker(bins["checkpoint"], store) == b"32\n", "checkpoint retry failed")
        data["replacement"] = digest((store / "HYBRID.CHECKPOINT").read_bytes())
        data["restored"] = digest(run_worker(bins["restore"], store))
    return data


def collect(work, compiler, bins):
    return {name: recover(work / name, compiler, bins, name == "hybrid") for name in ("row", "hybrid")}


def expected(wide):
    rows = [tuple((i << 32) + c for c in range(WIDTH)) for i in range(1, TOTAL + 1)] if wide else []
    records = [batch(i, [rows[i - 1]]) if wide else frame(i, i, [(i, i * 3, False)]) for i in range(1, TOTAL + 1)]
    prefix = b"".join(records[:CONFIRMED])
    wal = b"".join(records)
    head = hot_manifest(prefix, WIDTH, CONFIRMED, CONFIRMED) if wide else row_manifest(prefix, CONFIRMED)
    final = hot_manifest(wal, WIDTH, TOTAL, TOTAL) if wide else row_manifest(wal, TOTAL)
    replies = [word(i) * (1 if wide else 2) for i in range(1, TOTAL + 1)]
    expected = dict(ack_sha256=digest(b"".join(replies[:CONFIRMED])),
                    retry_sha256=digest(b"".join(replies[CONFIRMED:])), prefix_sha256=digest(prefix),
                    manifest_before_retry=digest(head), reopened=dict(WAL=digest(wal), MANIFEST=digest(final)))
    if wide:
        replacement, payload = snapshot(rows, wal, TOTAL)
        expected.update(checkpoint_write_bytes=88 + WIDTH * 8 * CONFIRMED,
                        original_snapshot=digest(b"".join(r[20:] for r in records[:BASELINE])),
                        replacement=digest(replacement), hot_rows=digest(payload), restored=digest(payload))
    return expected


def render(data):
    lines = ["### Recovery under queued writes", "",
             "| SIGKILL during | Confirmed rows recovered | In flight | Torn WAL bytes | New durable reply | < 2 s |",
             "| --- | ---: | ---: | ---: | ---: | --- |"]
    for name in ("row", "hybrid"):
        case = data[name]
        wide = name == "hybrid"
        for key, value in expected(wide).items():
            require(case[key] == value, f"{name} recovery mismatch for {key}")
        size = case["wal_write_bytes"]
        require(type(size) is int and size in ((12020,) if wide else (160, 240, 320)), "wrong write size")
        torn = size // 2 + 1
        require(type(case["wal_before_retry_bytes"]) is int and
                case["wal_before_retry_bytes"] == CONFIRMED * (12020 if wide else 80) + torn, "wrong WAL length")
        elapsed = case["rto_ns"]
        require(type(elapsed) is int and type(case["reaped_ns"]) is int and
                0 < case["reaped_ns"] < elapsed, "invalid recovery interval")
        label = "Hybrid WAL + checkpoint" if wide else f"Row group of {size // 80}"
        lines.append(f"| {label} | {CONFIRMED}/{CONFIRMED} | {TOTAL - CONFIRMED} | {torn} | "
                     f"{elapsed/1e6:.3f} ms | {'Yes' if elapsed < 2_000_000_000 else 'No'} |")
    lines += ["", "One controlled Linux process crash per case. Four Row clients queue a burst. "
              "One Hybrid client pipelines inserts while checkpoint replacement is suspended. "
              "Test-only linked builds stop after a partial file write. Time runs from SIGKILL submission "
              "through reaping, marker cleanup in the disposable store, reconnect and the first new "
              "durable reply from a release server. All pending requests are retried. The old checkpoint "
              "and its replacement are verified separately. This excludes fault detection and operator "
              "delays and cannot establish power-loss safety or a production recovery bound."]
    return "\n".join(lines)
