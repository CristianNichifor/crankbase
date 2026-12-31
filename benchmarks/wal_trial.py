# SPDX-License-Identifier: Apache-2.0
"""Compare checksum costs and matched append barriers on preassigned CBU1 groups."""

from hashlib import sha256
from pathlib import Path
import struct
import subprocess
from tempfile import TemporaryDirectory

from latency import describe, worker_command
from summary import require
from test_journal import crc32c, group, reply
from test_row import checksum
from word_oracle import xxh64
from test_updates import packet


ORDER = (1, 0, 0, 1)
ACK = struct.Struct("<4Q")


def records(i):
    return [packet(key, i + 1, 32 * i + key + 1) for key in range(32)]


def collect(work, bins):
    payload = b"".join(b"".join(records(i)) for i in range(16))
    digests = subprocess.check_output(worker_command(bins["digest_trial"]), input=payload[:len(payload)//2],
                                      cwd=work, timeout=30)
    runs = []
    for mode in ORDER:
        with TemporaryDirectory(dir=work) as directory:
            root = Path(directory)
            responses = subprocess.check_output(worker_command(bins["journal_trial"]), input=bytes([mode]) + payload,
                                                 cwd=root, timeout=60)
            scanned = subprocess.check_output(worker_command(bins["recover"]), cwd=root, timeout=30)
            files = {path.name: sha256(path.read_bytes()).hexdigest() for path in root.iterdir()}
            runs.append(dict(mode=mode, replies=responses.hex(), recovery=scanned.decode("ascii"), files=files))
    return dict(digests=digests.decode("ascii"), runs=runs)


def timings(raw):
    require(len(raw) == 16 * ACK.size, "missing journal replies")
    totals = []
    for i, (high, seal, sync, total) in enumerate(ACK.iter_unpack(raw), 1):
        require(high == 32 * i and seal > 0 and sync > 0 and total >= seal + sync, "invalid journal timing")
        totals.append(total)
    return totals


def render(data):
    lines = data["digests"].splitlines()
    require(len(lines) == 64 and all(token.isascii() and token.isdecimal() for token in lines),
            "invalid checksum trace")
    values = list(map(int, lines))
    digest = sha256()
    for i in range(16):
        rows = records(i)
        frame = group(32*i + 1, rows)
        digest.update(frame)
        if i < 8:
            payload = b"".join(rows)
            crc = crc32c(payload)
            require(values[i*8:i*8+4] == [checksum(payload), crc, crc, xxh64(payload)],
                    "checksum disagrees with oracle")
    costs = []
    for n, label in enumerate(("FNV-1a 64", "CRC32C with table setup", "CRC32C reused table", "XXH64 seed 0"), 4):
        times = describe(values[n::8])
        median = times["p50_ns"]
        costs.append(f"| {label} | {median/1000:.1f} | {times['max_ns']/1000:.1f} | {len(payload)/median:.2f} |")
    table = []
    for index, (mode, run) in enumerate(zip(ORDER, data["runs"], strict=True), 1):
        expected = {"JOURNAL": digest.hexdigest()}
        if mode:
            expected["TRIAL.HEAD"] = sha256(frame[-16:] + bytes(48)).hexdigest()
        require(type(run["mode"]) is int and run["mode"] == mode and run["files"] == expected
                and run["recovery"] == reply(16, 512, 16 * len(frame)).decode(), "journal replay differs")
        raw = bytes.fromhex(run["replies"])
        total = describe(timings(raw))
        medians = [describe([sample[n] for sample in ACK.iter_unpack(raw)])["p50_ns"] for n in (1, 2)]
        label = "With marker" if mode else "Journal only"
        table.append(f"| {index} | {label} | {medians[0]/1000:.1f} | {medians[1]/1000:.1f} | "
                     f"{total['p50_ns']/1e6:.3f} | {total['max_ns']/1e6:.3f} |")
    return "\n".join(["### Experimental WAL barriers and checksums", "",
        "| Checksum | p50 µs | Max µs | Median GB/s |", "| --- | ---: | ---: | ---: |", *costs, "",
        "Eight rotated orders on 384,640 bytes per round. Each method uses the same input in a round. "
        "All four matched independent implementations. CRC32C uses an 8 KiB table. "
        "The checksums have different error detection properties.", "",
        "| Run | Protocol | Seal p50 µs | Write + sync p50 µs | Total p50 ms | Max ms |",
        "| ---: | --- | ---: | ---: | ---: | ---: |", *table, "",
        "Each fresh file recovered 16 groups of 32 preassigned versions. All four journals matched the "
        "independent byte model. Both modes seal and sync each group. The marker adds a 64-byte replacement "
        "and directory sync. Totals exclude initialization, input, reply delivery and recovery. "
        "This isolates barrier cost on a separate format. The live TCP writer still publishes its manifest."])
