# SPDX-License-Identifier: Apache-2.0
"""Bounded Busy retries with scheduled latency and a lost CBJ2 acknowledgement."""

from contextlib import ExitStack
from hashlib import sha256
import os
from pathlib import Path
from select import select
from tempfile import TemporaryDirectory
from time import perf_counter_ns, sleep
from unittest.mock import patch

import generation_load
import journal_load
import latency
from resident import serve
import stress
from summary import require
import sustained
from retry_oracle import BUSY, CLIENTS, DEADLINE, EVENT, MAX_ATTEMPTS, backoff, verify
from test_row_server import receive


CASES = {"smoke": [(16, 50)], "chunk": [(cap, ms) for cap in (16, 32, 64) for ms in (5, 50, 500)]}
WAVES = {"smoke": 2, "chunk": 4}


def drive(peers, waves):
    rows = CLIENTS * waves
    samples = [dict(due_ns=i // CLIENTS * sustained.PERIOD, attempts=[]) for i in range(rows)]
    slots = list(range(CLIENTS))
    index = {peer: i for i, peer in enumerate(peers)}
    ready = [0] * CLIENTS
    pending = [None] * CLIENTS
    replies = [bytearray() for _ in peers]
    packets = [bytearray() for _ in samples]
    completed = 0
    start = perf_counter_ns()
    while completed < rows:
        now = perf_counter_ns() - start
        if now >= DEADLINE:
            raise TimeoutError("unresolved CBJ2 retries at drain deadline")
        wake = DEADLINE
        reads, writes = [], []
        for key, peer in enumerate(peers):
            if slots[key] >= rows:
                continue
            if pending[key] is not None and not pending[key]:
                reads.append(peer)
            elif ready[key] <= now:
                writes.append(peer)
            else:
                wake = min(wake, ready[key])
        readable, writable, _ = select(reads, writes, [], (wake - now) / 1e9)
        for peer in writable:
            key = index[peer]
            slot = slots[key]
            if pending[key] is None:
                pending[key] = memoryview(sustained.packet(key, slot // CLIENTS + 1))
            before = perf_counter_ns() - start
            try:
                sent = peer.send(pending[key])
            except BlockingIOError:
                continue
            if not sent:
                raise EOFError("short retry send")
            attempts = samples[slot]["attempts"]
            if len(pending[key]) == sustained.FRAME_BYTES:
                attempts.append(dict(send_ns=before))
            pending[key] = pending[key][sent:]
            if not pending[key]:
                attempts[-1]["submitted_ns"] = perf_counter_ns() - start
        for peer in readable:
            key = index[peer]
            slot = slots[key]
            part = peer.recv(stress.REPLY.size - len(replies[key]))
            if not part:
                raise EOFError("unexpected disconnect during scheduled writes")
            replies[key].extend(part)
            if len(replies[key]) != stress.REPLY.size:
                continue
            end = perf_counter_ns() - start
            sequence, high = stress.REPLY.unpack(replies[key])
            packets[slot].extend(replies[key])
            replies[key].clear()
            pending[key] = None
            attempts = samples[slot]["attempts"]
            attempts[-1].update(sequence=sequence, high=high, end_ns=end)
            if sequence == BUSY:
                require(len(attempts) < MAX_ATTEMPTS, "retry limit exceeded")
                ready[key] = end + backoff(slot, len(attempts))
            else:
                require(sequence > 0, "unexpected capacity response")
                completed += 1
                slots[key] += CLIENTS
                ready[key] = slots[key] // CLIENTS * sustained.PERIOD
    return dict(start_ns=start, samples=samples, reply_sha256=sha256(b"".join(packets)).hexdigest())


def trial(root, compiler, bins, cap, delay, waves):
    folder = root / "store"
    folder.mkdir()
    lost = CLIENTS * waves + 1
    trace = root / "trace"
    children = []
    with patch.dict(os.environ, CB_RETRY_STALL_MS=str(delay), CB_RETRY_LOSS=str(lost)), \
            trace.open("xb") as sink, serve(compiler, bins[f"retry{cap}"], root, places=CLIENTS,
                    stderr=sink, on_start=children.append) as (first, _), ExitStack() as stack:
        peers = stress.connections(first, stack, CLIENTS)
        pid = children[0].pid
        before = latency.writer_masks(pid)
        run = drive(peers, waves)
        after = latency.writer_masks(pid)
        rss = stress.memory(pid)
        # Separate from scheduled latency. Lose one real, durable ACK on
        # the wire and reconnect to the unwrapped writer after restart.
        first.settimeout(15)
        request = sustained.packet(0, waves + 1)
        for attempt in range(MAX_ATTEMPTS):
            first.sendall(request)
            response = first.recv(stress.REPLY.size)
            if not response:
                break
            while len(response) < stress.REPLY.size:
                part = first.recv(stress.REPLY.size - len(response))
                require(part, "truncated post-window reply")
                response += part
            require(response == stress.REPLY.pack(BUSY, lost - 1), "expected post-window disconnect")
            sleep(backoff(lost, attempt + 1) / 1e9)
        else:
            raise TimeoutError("lost reply probe could not enter writer")
    raw = trace.read_bytes()
    dropped = list(stress.REPLY.unpack_from(raw))
    events = [list(row) for row in EVENT.iter_unpack(raw[stress.REPLY.size:])]
    files = journal_load.files(folder)
    with serve(compiler, bins[f"intake{cap}"], root, places=1) as (peer, _):
        peer.sendall(request)
        retry = list(receive(peer))
        live = generation_load.live(peer, lost)
    run.update(cap=cap, delay_ms=delay, waves=waves, masks_before=before, masks_after=after,
               rss=rss, dropped=dropped, syncs=events, trace_sha256=stress.digest(raw), files=files,
               restarted=journal_load.files(folder), retry=retry, live=live, loss_busy=attempt)
    return run


def collect(work, compiler, bins, profile, plan):
    runs = []
    for cap, delay in CASES[profile]:
        with TemporaryDirectory(dir=work) as directory:
            run = trial(Path(directory), compiler, bins, cap, delay, WAVES[profile])
            run["metrics"] = verify(run, cap, delay, WAVES[profile], plan)
            runs.append(run)
    return dict(profile=profile, runs=runs)


def render(data, profile, plan):
    require(data["profile"] == profile and profile in CASES, "unexpected retry probe profile")
    lines = ["### Online CBJ2 admission under a delayed journal sync", "",
             "| Cap | Delay ms | Offered | Attempts | Busy / retries | Durable | Goodput/s | Client p50 / p99 ms | Busy p99 ms | Peak MiB |",
             "| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for (cap, delay), run in zip(CASES[profile], data["runs"], strict=True):
        stats = verify(run, cap, delay, WAVES[profile], plan)
        require(run["metrics"] == stats, "retry metrics differ from attempts")
        times = stats["scheduled"]
        busy = stats["busy_latency"]
        wait = f"{busy['p99_ns']/1e6:.3f}" if busy else "n/a"
        lines.append(f"| {cap} | {delay} | {stats['offered']} | {stats['attempts']} | {stats['busy']} | "
                     f"{stats['unique_writes']} | {stats['goodput']:.0f} | "
                     f"{times['p50_ns']/1e6:.3f} / {times['p99_ns']/1e6:.3f} | {wait} | "
                     f"{run['rss']['peak_kib']/1024:.2f} |")
    lines += ["", f"Each fresh writer received {WAVES[profile]} scheduled waves of 64 keys at 10 ms intervals. "
              "One request per key can be in flight. Backlog, Busy retries and jitter count toward client latency. "
              "Busy latency starts at the attempt's first send. Goodput counts only unique acknowledged writes "
              "over the longer of scheduled duration and time to last ACK.",
              "", "A Linux probe sleeps before the first nonempty journal sync. "
              "This blocks the writer and can delay Busy replies. The delay is synthetic. "
              "A capacity refusal, timeout, duplicate effect or unresolved request fails the trial. "
              "After each timed window one additional durable ACK was withheld by closing the send side. "
              "The unwrapped writer recovered that sequence after restart and its exact retry left both files unchanged."]
    return "\n".join(lines)
