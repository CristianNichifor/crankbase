# SPDX-License-Identifier: Apache-2.0
"""Sample one idle Hybrid daemon after routing distinct one-row tenant stores."""

from hashlib import sha256
from pathlib import Path
import struct
from time import monotonic, sleep

from resident import serve
from stress import memory
from summary import require
from tenant_cost import fixture, WIDTH


COUNTS = {"smoke": (1, 2, 4), "chunk": (1, 256, 512, 1024)}
REQUEST = struct.Struct("<4sHH")
REPLY = struct.Struct("<5Q")


def rollup(proc):
    try:
        lines = (proc / "smaps_rollup").read_text().splitlines()
    except (FileNotFoundError, PermissionError):
        return None
    fields = {}
    for line in lines:
        if line.startswith(("Rss:", "Private_Clean:", "Private_Dirty:")):
            key, value, unit = line.split()
            require(unit == "kB", "unexpected Linux smaps unit")
            fields[key[:-1]] = int(value)
    return fields


def descriptors(proc):
    entries = [str(fd.readlink()) for fd in (proc / "fd").iterdir()]
    return len(entries), sum(name.startswith("socket:[") for name in entries)


def wait_for_accept(proc):
    # This Linux launch inherits one listener. A successful connect alone
    # does not mean that the daemon has processed its accept event yet.
    deadline = monotonic() + 10
    while monotonic() < deadline:
        try:
            if descriptors(proc)[1] == 2:
                return
        except FileNotFoundError:
            pass  # A transient startup descriptor closed before readlink.
        sleep(0.005)
    raise TimeoutError("expected one listener and one accepted peer")


def batches(profile):
    yield 0, range(0), 0
    prior = 0
    for count in COUNTS[profile]:
        yield count, range(prior + 1, count + 1), 0
        prior = count
    # Revisit the oldest pinned store last, reading the opposite end of the row.
    yield prior, range(prior, 0, -1), WIDTH - 1


def query(peer, number, column):
    peer.sendall(REQUEST.pack(b"CBT1", number, column))
    reply = bytearray()
    while len(reply) < REPLY.size:
        part = peer.recv(REPLY.size - len(reply))
        if not part:
            raise EOFError("short tenant response")
        reply.extend(part)
    return reply


def collect(work, compiler, bins, profile):
    for number in range(1, COUNTS[profile][-1] + 1):
        files, _ = fixture(number)
        folder = work / str(number)
        folder.mkdir()
        for name, contents in files.items():
            (folder / name).write_bytes(contents)
    samples = []
    children = []
    with serve(compiler, bins["tenants"], work, places=1, on_start=children.append) as (peer, _):
        pid = children[0].pid
        proc = Path(f"/proc/{pid}")
        wait_for_accept(proc)
        for count, numbers, column in batches(profile):
            raw = b"".join(query(peer, number, column) for number in numbers)
            # Sample only while no query or reply is pending.
            sleep(0.05)
            fds, sockets = descriptors(proc)
            samples.append(dict(visited=count, replies=raw.hex(), reply_sha256=sha256(raw).hexdigest(),
                                descriptors=fds, sockets=sockets, rollup=rollup(proc),
                                **memory(pid)))
    return dict(profile=profile, connections=1, samples=samples)


def mapping_sizes(fields):
    if fields is None:
        return "—", "—"
    require(set(fields) == {"Rss", "Private_Clean", "Private_Dirty"}
            and all(type(v) is int and v >= 0 for v in fields.values()), "invalid smaps fields")
    private = fields["Private_Clean"] + fields["Private_Dirty"]
    require(fields["Rss"] > 0 and private <= fields["Rss"], "invalid smaps resident size")
    return fields["Rss"], private


def render(data, profile):
    require(profile in COUNTS and data["profile"] == profile and type(data["connections"]) is int
            and data["connections"] == 1, "unexpected tenant load plan")
    lines = ["### Idle Hybrid daemon after tenant reads", "",
             "| Pass | Visited stores | Pinned manifest bytes | RSS KiB | High water KiB | Mapped RSS KiB | Private KiB | Open FDs |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    baseline = None
    for sample, (count, numbers, column) in zip(data["samples"], batches(profile), strict=True):
        require(type(sample["visited"]) is int and sample["visited"] == count, "incorrect visited count")
        raw = bytes.fromhex(sample["replies"])
        require(len(raw) == len(numbers)*REPLY.size and sha256(raw).hexdigest() == sample["reply_sha256"],
                "invalid tenant reply trace")
        for number, response in zip(numbers, REPLY.iter_unpack(raw), strict=True):
            visited = number if column == 0 else count
            require(response == (number, column, (number << 32) + column, visited, 64*visited),
                    "wrong tenant value or manifest occupancy")
        require(type(sample["sockets"]) is int and sample["sockets"] == 2,
                "expected one listener and one accepted connection")
        fds = sample["descriptors"]
        if baseline is None:
            baseline = fds
        require(type(fds) is int and fds >= 2 and fds == baseline, "tenant descriptor count changed")
        rss, peak = sample["rss_kib"], sample["peak_kib"]
        require(type(rss) is int and type(peak) is int and 0 < rss <= peak, "invalid tenant RSS")
        mapped, private = mapping_sizes(sample["rollup"])
        label = "Baseline" if count == 0 else ("First visit" if column == 0 else "Revisit")
        lines.append(f"| {label} | {count:,} | {64*count:,} | {rss:,} | {peak:,} | {mapped} | {private} | {fds} |")
    lines += ["", "One read-only process and one persistent connection. The driver visits distinct single-row "
              "fixtures in ascending order and revisits them in reverse, verifying the first and last column. "
              "Samples follow a 50 ms idle interval. Pinned bytes show occupancy of a preallocated 65,536-byte manifest table.",
              "", "RSS and high water come from Linux status. Mapped RSS and private clean plus dirty pages "
              "come from smaps_rollup when available. Preallocated capacity and shared workspace contribute "
              "to process memory. These samples exclude kernel socket memory and do not establish an incremental "
              "cost per tenant, concurrent write capacity or access control."]
    return "\n".join(lines)
