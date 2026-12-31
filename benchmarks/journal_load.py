# SPDX-License-Identifier: Apache-2.0
"""Compare persistent CVM1 and CBJ2 writers on identical scheduled TCP workloads."""

from contextlib import ExitStack
import hashlib
from pathlib import Path
import socket
import subprocess
from tempfile import TemporaryDirectory

from latency import check_masks, worker_command, writer_masks
from resident import serve
import stress
from summary import require
import sustained
from test_journal import reply
from test_journal64 import group
from test_row_server import receive


PEERS = 64
WAVES = {"smoke": 4, "chunk": 64}
ORDER = ("CVM1", "CBJ2", "CBJ2", "CVM1")


def files(folder):
    result = {}
    for path in folder.iterdir():
        with path.open("rb") as stream:
            result[path.name] = hashlib.file_digest(stream, "sha256").hexdigest()
    return result


def journal_trial(root, compiler, bins, waves):
    folder = root / "store"
    folder.mkdir()
    children = []
    points = sustained.sample_points(PEERS * waves)
    with serve(compiler, bins["journal_server"], root, places=PEERS,
               on_start=children.append) as (first, _), ExitStack() as stack:
        peers = stress.connections(first, stack, PEERS)
        flags = [peer.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY) for peer in peers]
        masks = writer_masks(children[0].pid)
        data = stress.drive(peers, sustained.PERIOD, children[0].pid, rows=PEERS * waves,
                            drain=sustained.DRAIN, sample_at=set(points),
                            request=lambda i: sustained.packet(i % PEERS, i // PEERS + 1))
        retry = sustained.probe(first, waves)
    scanned = subprocess.check_output(worker_command(bins["recover64"]), cwd=folder, timeout=60)
    data.update(clients=PEERS, waves=waves, memory_after=points, client_nodelay=flags,
                cpu_masks=masks, retry=retry, recovery=scanned.decode("ascii"),
                journal_bytes=(folder / "JOURNAL").stat().st_size)
    data["metrics"], _ = journal_metrics(data, waves)
    return data


def journal_metrics(data, waves):
    rows = PEERS * waves
    points = sustained.sample_points(rows)
    require(data["clients"] == PEERS and data["waves"] == waves and data["memory_after"] == points,
            "changed CBJ2 workload")
    flags = data["client_nodelay"]
    require(flags == [1] * PEERS and all(type(n) is int for n in flags), "CBJ2 client socket options differ")
    records, groups = stress.verify_schedule(data, PEERS, sustained.PERIOD, rows, len(points), sustained.DRAIN)
    expected_bytes = rows * sustained.FRAME_BYTES + 44 * len(groups)
    require(data["journal_bytes"] == expected_bytes and
            data["recovery"] == reply(len(groups), rows, expected_bytes).decode(), "unexpected CBJ2 recovery")
    samples = data["samples"]
    require(data["retry"] == stress.REPLY.pack(samples[-PEERS]["sequence"], rows).hex(),
            "CBJ2 retry changed sequence")
    elapsed = max(waves * sustained.PERIOD, max(sample["end_ns"] for sample in samples))
    result = stress.summarize([data], groups, samples, elapsed, stress.max_pending(samples))
    result.update(elapsed_ns=elapsed, inserts=PEERS, updates=rows - PEERS)
    return result, records


def journal_hash(slots, groups):
    # Reconstruct each assigned frame in commit order, keeping a single group
    # in memory. The independent encoder covers headers, XXH64 and footers.
    digest = hashlib.sha256()
    start = 0
    for size in groups:
        rows = [sustained.packet(slots[i] % PEERS, slots[i] // PEERS + 1, i + 1)
                for i in range(start, start + size)]
        digest.update(group(start + 1, rows))
        start += size
    return digest.hexdigest()


def collect(work, compiler, bins, profile):
    runs = []
    waves = WAVES[profile]
    for version in ORDER:
        with TemporaryDirectory(dir=work) as directory:
            root = Path(directory)
            if version == "CBJ2":
                writer = bins["journal_server"]
                data = journal_trial(root, compiler, bins, waves)
            else:
                writer = bins["updates"]
                data = sustained.trial(root, compiler, bins, PEERS, waves)
            before = files(root / "store")
            retries = bytearray()
            with serve(compiler, writer, root, places=1) as (peer, _):
                for key in range(PEERS):
                    peer.sendall(sustained.packet(key, waves))
                    retries.extend(stress.REPLY.pack(*receive(peer)))
            runs.append(dict(version=version, observation=data, reopened=retries.hex(),
                             before=before, after=files(root / "store")))
    return dict(profile=profile, period_ns=sustained.PERIOD, runs=runs)


def render(data, profile, plan):
    require(profile in WAVES and data["profile"] == profile and data["period_ns"] == sustained.PERIOD,
            "unexpected paired writer workload")
    waves = WAVES[profile]
    lines = ["### Persistent Hybrid writer comparison", "",
             "| Run | Writer | Writes/s | p50 ms | p95 ms | p99 ms | p99.9 ms | Max ms | Writes/commit | Peak outstanding | Peak RSS MiB |",
             "| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for index, (version, run) in enumerate(zip(ORDER, data["runs"], strict=True), 1):
        require(run["version"] == version, "unexpected paired writer order")
        observed = run["observation"]
        check_masks(observed["cpu_masks"], plan)
        if version == "CBJ2":
            result, slots = journal_metrics(observed, waves)
            expected = {"JOURNAL": journal_hash(slots, result["group_sizes"])}
        else:
            result = sustained.metrics(observed, PEERS, waves)
            expected = {"VERSIONS.WAL": observed["wal_sha256"], "VERSIONS.MANIFEST": observed["manifest_sha256"]}
        require(result == observed["metrics"], "paired writer metrics differ from scheduled replies")
        require(run["before"] == expected == run["after"], "unexpected files before or after restart")
        retries = b"".join(stress.REPLY.pack(s["sequence"], PEERS * waves) for s in observed["samples"][-PEERS:])
        require(run["reopened"] == retries.hex(), "unexpected acknowledgement on restart")
        times = " | ".join(f"{result['latency'][k + '_ns']/1e6:.3f}" for k in ("p50", "p95", "p99", "p999", "max"))
        lines.append(f"| {index} | {version} | {result['replies_per_second']:.0f} | {times} | "
                     f"{result['group_commit_avg_batch_size']:.2f} | {result['max_due_pending']} | "
                     f"{result['peak_rss_kib']/1024:.2f} |")
    lines += ["", f"Two opposite orders on fresh stores. Each run schedules {waves} waves of {PEERS} "
              "1,500-column writes at 10 ms intervals. Latency starts at scheduled arrival. Rates include drain. "
              "Peak outstanding includes unsent requests.", "",
              "CVM1 publishes a manifest per group. Experimental CBJ2 seals each group and syncs the journal. "
              "Both retried key zero before shutdown and every latest key after reopening, preserving sequence "
              "numbers and exact file hashes. Recovery and retries are outside timing. These short trials "
              "cannot establish sustained capacity or power-loss durability."]
    return "\n".join(lines)
