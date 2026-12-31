# SPDX-License-Identifier: Apache-2.0
"""Size independent single-row Hybrid directories on the benchmark filesystem."""

from hashlib import sha256
import subprocess

from latency import worker_command
from summary import require
from test_checkpoint import image, live
from test_hybrid import batch, manifest


COUNTS = {"smoke": 4, "chunk": 64}
WIDTH = 1500


def fixture(number):
    # Reuse the same batch ID across stores. Every column identifies its owner.
    rows = [tuple((number << 32) + column for column in range(WIDTH))]
    packet = batch(1, rows)
    head = manifest(packet, WIDTH, 1, 1)
    return {"HYBRID.WAL": packet, "HYBRID.MANIFEST": head,
            "HYBRID.CHECKPOINT": image(head, rows)}, live(rows)


def observe(folder, restore):
    result = subprocess.check_output(worker_command(restore), cwd=folder, timeout=30)
    files = {}
    for path in folder.iterdir():
        stat = path.stat()
        require(path.is_file() and not path.is_symlink() and stat.st_nlink == 1, "expected private regular files")
        files[path.name] = dict(size=stat.st_size, blocks=stat.st_blocks, sha256=sha256(path.read_bytes()).hexdigest())
    return dict(directory_blocks=folder.stat().st_blocks, files=files, restored_sha256=sha256(result).hexdigest())


def collect(work, bins, profile):
    stores = []
    for number in range(1, COUNTS[profile] + 1):
        folder = work / str(number)
        folder.mkdir()
        expected, _ = fixture(number)
        for key, payload in (("hybrid", expected["HYBRID.WAL"]), ("checkpoint", b"")):
            reply = subprocess.check_output(worker_command(bins[key]), cwd=folder, input=payload, timeout=30)
            require(reply == b"1\n", "expected a single tenant row")
        stores.append(observe(folder, bins["restore"]))
    return dict(profile=profile, stores=stores, first_reopened=observe(work / "1", bins["restore"]))


def allocated(blocks):
    require(type(blocks) is int and blocks >= 0, "invalid block count")
    return blocks * 512


def render(data, profile):
    require(profile in COUNTS and data["profile"] == profile and len(data["stores"]) == COUNTS[profile],
            "unexpected tenant workload")
    count = COUNTS[profile]
    sizes = {}
    totals = {}
    directories = 0
    for number, store in enumerate(data["stores"], 1):
        expected, restored = fixture(number)
        require(store["restored_sha256"] == sha256(restored).hexdigest(), "wrong tenant restore")
        require(set(store["files"]) == set(expected), "wrong retained file set")
        directories += allocated(store["directory_blocks"])
        for name, contents in expected.items():
            entry = store["files"][name]
            require(type(entry["size"]) is int and entry["size"] == len(contents)
                    and entry["sha256"] == sha256(contents).hexdigest(), "wrong retained tenant file")
            sizes[name] = len(contents)
            totals[name] = totals.get(name, 0) + allocated(entry["blocks"])
    first, reopened = data["stores"][0], data["first_reopened"]
    # Re-read file identity even if the filesystem updated block accounting.
    allocated(reopened["directory_blocks"])
    require(reopened["restored_sha256"] == first["restored_sha256"]
            and set(reopened["files"]) == set(first["files"]), "first tenant restore changed")
    for name in sizes:
        entry = reopened["files"][name]
        allocated(entry["blocks"])
        require(type(entry["size"]) is int and entry["size"] == sizes[name]
                and entry["sha256"] == first["files"][name]["sha256"], "first tenant file changed")
    lines = ["### Separate Hybrid directories", "",
             f"{count} independent directories, one distinct 1,500-column row each. Every checkpoint restored "
             "the expected row. The first store was reopened after writing the others.", "",
             "| Retained file | Logical bytes per store | Logical bytes in all stores | Allocated bytes in all stores |",
             "| --- | ---: | ---: | ---: |"]
    for name, size in sizes.items():
        lines.append(f"| {name} | {size:,} | {count*size:,} | {totals[name]:,} |")
    logical = sum(sizes.values())
    lines += [f"| File total | {logical:,} | {count*logical:,} | {sum(totals.values()):,} |", "",
              f"Directory entries add {directories:,} reported bytes across all stores. Allocation uses Linux "
              "st_blocks × 512 and excludes the parent directory and unreported filesystem metadata. "
              "Each command ran in a fresh process. This measures retained storage only. It cannot establish "
              "idle tenant RAM, isolation in a shared daemon or concurrent tenant capacity."]
    return "\n".join(lines)
