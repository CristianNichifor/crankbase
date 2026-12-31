# SPDX-License-Identifier: Apache-2.0
"""Summarize selected engine checks using GitHub Actions step outcomes."""

import argparse
from collections import Counter
import json
import os
from pathlib import Path
import re

CHECKS = {
    "backends": "Column formatting, types, backend agreement and benchmark tests",
    "row": "Row batch replay and historical reads",
    "row_recovery": "Row recovery, grouped writes and pinned readers",
    "automatic": "Automatic Row grouping and recovery",
    "hybrid": "Hybrid wide-row log recovery and replay",
    "exports": "Freestanding entry points and object sizes",
    "pages": "Native page operations against seeded rows",
    "query": "Queries over prebuilt pages",
    "snapshots": "Snapshot reopen and rejection of corrupt files",
    "index": "Selective reads and interrupted index publication",
    "append": "Column append, retry and crash recovery",
    "ingest": "Indexed append across index and manifest publication",
    "column_session": "Streaming Column writer recovery across batches",
    "server": "Loopback projection, pinned metadata and peer isolation",
    "simd": "Vector builds and hosted scan",
    "rle": "Run-length encoding and decoding",
    "codecs": "Dictionary and bit packing against independent models",
    "tails": "Compact partial pages and round trips",
    "sanitize": "Address and undefined behavior checks across a page boundary",
    "scan": "Generated scan results and throughput",
    "persist": "Persisted snapshot replay across a logical chunk",
}

# Each line reports a planned case count before the sweep runs. Only a
# successful step establishes that every case in its traces completed.
TRACES = {
    "row_recovery": (
        ("row-store/recovery.txt", (r"row first events=[DWFR]+ cases=", r"row second events=[DWFR]+ cases=")),
        ("row-store/session-recovery.txt",
         (r"session groups=2 first_events=[DWFR]+ second_events=[DWFR]+ second_fault_cases=",)),
    ),
    "automatic": (("row-store/automatic.txt", (r"automatic events=[DWFR]+ cases=",)),),
    "hybrid": (("hybrid/recovery.txt",
                (r"hybrid first events=[DWFR]+ cases=", r"hybrid second events=[DWFR]+ cases=")),),
    "column_session": (("loader/column-session.txt", (r"column session events=[DWFR]+ cases=",)),),
    "index": (("indexer/recovery.txt", (r"index events=[DWFR]+ segments=2 cases=",)),),
    "append": (("loader/recovery.txt", (r"generation=2 events=[DWFR]+ cases=", r"generation=1 events=[DWFR]+ cases=")),),
    "ingest": (("loader/ingest-recovery.txt", (r"indexed generation=2 events=[DWFR]+ cases=",)),),
}
STATUS = {"failure": "Failed", "cancelled": "Cancelled", "success": "Passed", "skipped": "Skipped"}


def fault_count(path, prefixes):
    try:
        lines = path.read_text(encoding="ascii").splitlines()
    except (OSError, UnicodeError):
        return None
    if len(lines) != len(prefixes):
        return None
    count = 0
    for line, prefix in zip(lines, prefixes):
        match = re.fullmatch(prefix + r"([1-9][0-9]{0,8})", line)
        if not match:
            return None
        count += int(match[1])
    return count


def revision(value):
    return f"`{value[:12]}`" if re.fullmatch(r"[a-fA-F0-9]{40}", value) else "unavailable"


def render(root, steps, engine="", compiler=""):
    rows = []
    counts = Counter()
    completed_faults = []
    for key, description in CHECKS.items():
        outcome = steps.get(key, {}).get("outcome")
        status = STATUS.get(outcome, "Not run" if outcome is None else "Unknown")
        counts[status] += 1
        faults = "—"
        if status == "Passed" and key in TRACES:
            values = [fault_count(root / name, patterns) for name, patterns in TRACES[key]]
            if None in values:
                faults = " + ".join("Unavailable" if v is None else str(v) for v in values)
            else:
                completed_faults.append(sum(values))
                faults = f"{sum(values):,}"
        rows.append((status, f"| {status} | {description} | {faults} |"))
    summary = " · ".join(f"{counts[label]} {label.lower()}" for label in (*STATUS.values(), "Not run", "Unknown")
                         if counts[label])
    if completed_faults:
        summary += f" · {sum(completed_faults):,} injected faults verified"
    lines = ["## Engine checks", "", f"**{summary}**", "",
             f"CrankBase {revision(engine)} · Crank {revision(compiler)}", "",
             "| Result | Check | Fault cases |", "| --- | --- | ---: |"]
    lines.extend(line for _, line in sorted(rows, key=lambda row: row[0] != "Failed"))
    return "\n".join(lines)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    print(render(args.directory, json.loads(os.environ.get("STEPS_JSON", "{}")),
                 os.environ.get("ENGINE_REV", ""), os.environ.get("COMPILER_REV", "")))
