# SPDX-License-Identifier: Apache-2.0
"""Exercise two CBJ2 switches in one writer with a pinned reader and an external exporter."""

from contextlib import ExitStack, contextmanager
from hashlib import sha256
import os
from select import select
import struct
import subprocess

import journal_load
import journal_oracle
import latency
from resident import serve
import stress
from summary import require
import sustained
from test_row import checksum
from test_journal64 import group
from test_row_server import receive


SPAN = 65536
CLIENTS = 64


@contextmanager
def process(work, program, cpu, *, stderr=None):
    # Set affinity before exec, then restore the single driver thread.
    prior = os.sched_getaffinity(0)
    try:
        os.sched_setaffinity(0, {cpu})
        child = subprocess.Popen([program], cwd=work, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr)
    finally:
        os.sched_setaffinity(0, prior)
    with child:
        try:
            yield child
        finally:
            if child.poll() is None:
                child.kill()


def drive(peers, pid, base, on_sample=None):
    return stress.drive(peers, sustained.PERIOD, pid, rows=SPAN, drain=sustained.DRAIN,
                        request=lambda i: sustained.packet(i % CLIENTS, (base + i) // CLIENTS + 1),
                        sample_at=set(sustained.sample_points(SPAN)), on_sample=on_sample)


def snapshot(reader, high):
    require(select([reader.stdout], [], [], 120)[0], "pinned reader timed out")
    require(reader.stdout.readline() == f"{high}\n".encode(), "unexpected pinned LSN")


def release(reader):
    output, _ = reader.communicate(b"R", timeout=180)
    require(reader.returncode == 0, "generation replay failed")
    return sha256(output).hexdigest()


def export(work, bins):
    return int(subprocess.check_output(latency.worker_command(bins["export_generation"]), cwd=work, timeout=240))


def seals(store, generation, run, *, clients=CLIENTS):
    # Capture the checksummed headers and footers while the raw journal
    # remains pinned. The PAX oracle independently verifies every cell.
    buf = bytearray()
    _, sizes = stress.verify_schedule(run, clients, sustained.PERIOD, SPAN,
                                      len(sustained.sample_points(SPAN)), sustained.DRAIN,
                                      base=(generation - 1) * SPAN)
    with (store / f"j{generation:016x}").open("rb") as stream:
        for size in sizes:
            buf.extend(stream.read(24))
            stream.seek(size * sustained.FRAME_BYTES, os.SEEK_CUR)
            buf.extend(stream.read(20))
        require(not stream.read(1), "unexpected bytes beyond sealed journal")
    return buf.hex()


def live(peer, high):
    peer.settimeout(180)
    peer.sendall(stress.HEADER.pack(b"CBL1", 1500, 0, 0, 0) + bytes(12000))
    require(receive(peer) == (CLIENTS, high), "wrong live snapshot boundary")
    payload = bytearray()
    while len(payload) < CLIENTS * sustained.FRAME_BYTES:
        chunk = peer.recv(CLIENTS * sustained.FRAME_BYTES - len(payload))
        if not chunk:
            raise EOFError("short live snapshot")
        payload.extend(chunk)
    return stress.digest(payload)


def collect(work, compiler, bins, profile, plan):
    if profile == "smoke":
        return None
    store = work / "store"
    store.mkdir()
    children = []
    observed = []
    trace = work / "cutovers"
    with trace.open("xb") as sink, serve(compiler, bins["online"], work, places=CLIENTS,
            stdout=sink, on_start=children.append) as (first, _), ExitStack() as stack:
        peers = stress.connections(first, stack, CLIENTS)
        pid = children[0].pid
        masks = latency.writer_masks(pid)
        initial = drive(peers, pid, 0)
        # Reuse the same immutable input in isolated diagnostic stores.
        seed = (store / "ACTIVE").read_bytes()
        with process(work, bins["pinned_current"], plan["worker"]) as reader:
            snapshot(reader, SPAN)
            with process(work, bins["export_generation"], plan["worker"]) as bg:
                worker = sorted(os.sched_getaffinity(bg.pid))

                def sample(count):
                    observed.append([count, bg.poll() is None])

                concurrent = drive(peers, pid, SPAN, sample)
                answer, _ = bg.communicate(timeout=240)
                require(bg.returncode == 0 and answer == b"1\n", "first export failed")
            parent_retained = (store / "j0000000000000001").is_file()
            captured = [seals(store, 1, initial), seals(store, 2, concurrent)]
            os.link(store / "j0000000000000001", work / "parent")
            # Hold the older pin during publication of generation two. Only
            # generation one should be retained by this reader.
            first.settimeout(120)
            first.sendall(sustained.packet(0, SPAN * 2 // CLIENTS + 1))
            next_ack = receive(first)
            current = live(first, SPAN * 2 + 1)
            exported = [export(work, bins)]
            retained = sorted(p.name for p in store.glob("j*"))
            old_view = release(reader)
        with process(work, bins["pinned_current"], plan["worker"]) as reader:
            snapshot(reader, SPAN * 2)
            fresh_view = release(reader)
        exported.append(export(work, bins))
    # Restart after both old journals have been reclaimed and check every
    # latest version, including the first update in the third generation.
    retries = bytearray()
    with serve(compiler, bins["online"], work, places=1, stdout=subprocess.DEVNULL) as (peer, _):
        peer.settimeout(180)
        for key in range(CLIENTS):
            peer.sendall(sustained.packet(key, 2 * SPAN // CLIENTS + (key == 0)))
            retries.extend(stress.REPLY.pack(*receive(peer)))
        reopened = live(peer, SPAN * 2 + 1)
    import export_load
    diagnostic = export_load.collect(work, compiler, bins, seed, plan)
    return dict(live=[current, reopened], retained=retained, diagnostic=diagnostic, runs=[initial, concurrent], seals=captured, masks=masks, worker=worker, observed=observed,
                cutovers=list(map(int, trace.read_text().splitlines())), parent_retained=parent_retained,
                snapshots=[old_view, fresh_view], next_ack=list(next_ack), retries=retries.hex(),
                exported=exported, files=journal_load.files(store))


def fingerprint(words):
    body = struct.pack(f"<{len(words)}Q", *words)
    return stress.digest(body + struct.pack("<Q", checksum(body)))


def metadata(raw, groups, generation):
    from test_journal64 import header
    data = bytes.fromhex(raw)
    require(len(data) == 44 * len(groups), "missing CBJ2 seals")
    end = (generation - 1) * SPAN
    for i, size in enumerate(groups):
        block = data[i*44:(i+1)*44]
        require(block[:24] == header(end + 1, size) and block[24:28] == b"END2"
                and block[-8:] == struct.pack("<Q", end + size), "journal group differs from replies")
        end += size
    return SPAN * sustained.FRAME_BYTES + len(data), checksum(data)


def verify(data, plan):
    latency.check_masks(data["masks"], plan)
    require(data["worker"] == [plan["worker"]], "export CPU differs from plan")
    points = sustained.sample_points(SPAN)
    require([count for count, _ in data["observed"]] == points, "missing exporter samples")
    flags = [running for _, running in data["observed"]]
    require(all(type(v) is bool for v in flags) and flags == sorted(flags, reverse=True),
            "impossible exporter lifetime")
    require(data["parent_retained"] is True and data["exported"] == [2, 0],
            "reclamation violated the reader pin or export order")
    switches = data["cutovers"]
    require(len(switches) == 4 and all(type(n) is int and n > 0 for n in switches)
            and switches[::2] == [SPAN, SPAN * 2], "wrong cutover trace")
    stats = []
    expected = {}
    snapshots = []
    sizes, digests = [0] * 16, [0] * 16
    require(len(data["runs"]) == len(data["seals"]) == 2, "expected two generation schedules")
    for generation, run in enumerate(data["runs"], 1):
        base = (generation - 1) * SPAN
        _, groups = stress.verify_schedule(run, CLIENTS, sustained.PERIOD, SPAN, len(points), sustained.DRAIN, base=base)
        samples = run["samples"]
        last = next(s for s in samples if s["sequence"] == base + SPAN)
        require(switches[generation * 2 - 1] <= last["end_ns"] - last["send_ns"],
                "switch outside boundary request")
        times = latency.describe([s["end_ns"] - s["due_ns"] for s in samples])
        stats.append(times)
        hashes, word_hash = journal_oracle.pax(samples, base=base, generation=generation)
        expected.update(hashes)
        size, seal = metadata(data["seals"][generation - 1], groups, generation)
        sizes[generation - 1], digests[generation - 1] = size, seal
        expected[f"m{generation:016x}"] = fingerprint([0x314D4247, 1, SPAN, generation, size, seal, word_hash])
        latest = [s["sequence"] for s in samples[-CLIENTS:]]
        frames = [sustained.packet(k, generation * SPAN // CLIENTS, seq) for k, seq in enumerate(latest)]
        snapshots.append(sha256(b"".join(frames)).hexdigest())
    require(data["snapshots"] == snapshots, "pinned generation differs from assigned versions")
    high = 2 * SPAN + 1
    replies = b"".join(stress.REPLY.pack(seq, high) for seq in [high, *latest[1:]])
    tail = sustained.packet(0, 2 * SPAN // CLIENTS + 1, high)
    expected_live = stress.digest(tail + b"".join(frames[1:]))
    require(data["live"] == [expected_live, expected_live], "live snapshot differs after recovery")
    require(data["retained"] == ["j0000000000000001", "j0000000000000003"], "pin retained unrelated journal")
    require(data["next_ack"] == [high, high] and data["retries"] == replies.hex(),
            "third generation acknowledgement or restart retry differs")
    expected["j0000000000000003"] = stress.digest(group(high, [tail]))
    expected["ACTIVE"] = fingerprint([0x31474243, 1, SPAN, 3, *sizes, *digests])
    require(data["files"] == expected,
            "wrong generation payloads or unreclaimed journals")
    return stats


def render(data, profile, plan):
    if profile == "smoke":
        require(data is None, "unexpected generation trial")
        return "The two full online generation switches run only in the chunk profile."
    stats = verify(data, plan)
    through = max((i for i, live in data["observed"] if live), default=0)
    lines = ["### Online CBJ2 generation experiment", "",
             "| Sealed LSN | Switch ms | Under 1 ms | Client p50 ms | Client p99 ms |",
             "| ---: | ---: | --- | ---: | ---: |"]
    for high, switch, values in zip(data["cutovers"][::2], data["cutovers"][1::2], stats, strict=True):
        lines.append(f"| {high:,} | {switch/1e6:.3f} | {'Yes' if switch < 1_000_000 else 'No'} | "
                     f"{values['p50_ns']/1e6:.3f} | {values['p99_ns']/1e6:.3f} |")
    status = (f"The first exporter was still running at {through:,} replies in the second window. "
              if through else "The samples did not establish export overlap. ")
    lines += ["", "One writer served two separately scheduled 64-peer windows. Switch time starts after "
              "the last group sync and includes successor creation and publication. "
              + status + "The old snapshot survived both export and the next switch. A new snapshot saw both "
              "sealed generations. Both journals were reclaimed and all 64 retries matched after restart."]
    import export_load
    lines += ["Only the selected first journal survived publication of the second checkpoint. "
              "The live view included the active update before and after restart.", "",
              export_load.render(data["diagnostic"], data, plan)]
    return "\n".join(lines)
