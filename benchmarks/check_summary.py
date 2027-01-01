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
    "row_recovery": "Row recovery, grouped writes, transaction conflicts and pinned reads",
    "automatic": "Automatic Row grouping and recovery",
    "hybrid": "Hybrid wide-row log recovery and replay",
    "row_tcp": "Row loopback inserts and retries",
    "tcp_faults": "Row and Hybrid TCP recovery after acknowledgement",
    "pressure": "Hybrid slow sync, delayed Busy retries and online 16/32/64 reservation limits",
    "generations": "Online CBJ2 live reads, pin churn and crash recovery through 128 eight-row generations",
    "rotation": "CBJ2 rotation, archive replay and 4,096-key primary index with FIFO eviction",
    "journal_server": "Hybrid CBJ2 TCP durability and restart",
    "admission": "Hybrid admission, Busy retries and slot reuse",
    "tenants": "Tenant selection, checkpoint routing and snapshot pinning",
    "journal": "Journal recovery, corruption, interruption and sparse delta retries",
    "mixed": "Scoped writes, current Hybrid SELECT, INSERT, conditional UPDATE, retry, checkpoint index replay and published pgwire history across cutovers",
    "updates": "CVM1 control writes, current values and history export",
    "paced": "Paced and blocked history export, sliced loads and retries",
    "hybrid_tcp": "Hybrid loopback wide writes and replay",
    "checkpoint": "Hybrid compact checkpoints, restore and interrupted replacement",
    "exports": "Freestanding entry points and object sizes",
    "pages": "Native page operations against seeded rows",
    "query": "Queries over prebuilt pages",
    "catalog": "Typed catalog revisions, nullable adaptive pages, direct range masks, reopen and atomic replacement faults",
    "snapshots": "Snapshot reopen and rejection of corrupt files",
    "index": "Selective reads, authorized SQL and interrupted index publication",
    "append": "Column append, retry and crash recovery",
    "ingest": "Indexed append across index and manifest publication",
    "column_session": "Streaming Column writer recovery across batches",
    "server": "Loopback projection, pinned metadata, simple and extended pgwire with psql, psycopg and pgx",
    "simd": "Vector builds and hosted scan",
    "rle": "Run-length encoding and decoding",
    "codecs": "Dictionary, packing and adaptive block selection against independent models",
    "tails": "Compact partial pages and round trips",
    "sanitize": "Address and undefined behavior checks across a page boundary",
    "scan": "Generated scan results and throughput",
    "persist": "Persisted snapshot replay across a logical chunk",
}

# Capture only events targeted by each sweep. The Row session and TCP
# server record setup too, but inject faults only during the second commit.
TRACES = {
    "row_recovery": {
        "row-store/recovery.txt": (r"row first events=(DFDWFRDDWFWFRDD) cases=",
                                   r"row second events=(DWFWFRDD) cases="),
        "row-store/session-recovery.txt": (
            r"session groups=2 first_events=DFDWFRDDWFWFRDD second_events=(WFWFRDD) second_fault_cases=",),
    },
    "automatic": {"row-store/automatic.txt": (r"automatic events=(DWFWFRDD) cases=",)},
    "tcp_faults": {"row-store/tcp.txt": (
        r"tcp first_events=DFDWFRDDWFWFRDD second_events=(WFWFRDD) cases=",
        r"hybrid-tcp first_events=DFDWFRDDWFWFRDD second_events=(WFWFRDD) cases=",
        r"updates-tcp first_events=DFDWFRDDWFWFRDD second_events=(WFWFRDD) cases=",)},
    "rotation": {"hybrid/rotation.txt": (r"rotation events=(FDWWWWFWFDWFWFDRDDUXD) cases=",)},
    "checkpoint": {"hybrid/checkpoint-recovery.txt": (r"checkpoint prior=1 next=17 events=(DWFRDD) cases=",)},
    "hybrid": {"hybrid/recovery.txt": (r"hybrid first events=(DFDWFRDDWFWFRDD) cases=",
                                       r"hybrid second events=(DWFWFRDD) cases=")},
    "column_session": {"loader/column-session.txt": (r"column session events=(W+FD*W+FRDD+W+FRDD+) cases=",)},
    "index": {"indexer/recovery.txt": (r"index events=(WFRDDWFRDD) segments=2 cases=",)},
    "append": {"loader/recovery.txt": (r"generation=2 events=(D*W+FD+W+FRDD+) cases=",
                                       r"generation=1 events=(D*W+FD+W+FRDD+) cases=")},
    "ingest": {"loader/ingest-recovery.txt": (r"indexed generation=2 events=(D+W+FD*W+FRDD+W+FRDD+) cases=",)},
}
STATUS = {"failure": "Failed", "cancelled": "Cancelled", "success": "Passed", "skipped": "Skipped"}


def fault_count(path, prefixes):
    try:
        lines = path.read_text(encoding="ascii").splitlines()
    except (OSError, UnicodeError) as error:
        raise ValueError(f"unreadable trace ({type(error).__name__})") from error
    if len(lines) != len(prefixes):
        raise ValueError(f"expected {len(prefixes)} trace lines, found {len(lines)}")
    count = 0
    for number, (line, prefix) in enumerate(zip(lines, prefixes), 1):
        match = re.fullmatch(prefix + r"([1-9][0-9]{0,8})", line)
        if not match:
            raise ValueError(f"line {number} has unexpected events, label or case count")
        events, cases = match.groups()
        # Every operation gets before/after termination and an I/O error.
        # Writes also get short and torn writes.
        planned = 3 * len(events) + 2 * events.count("W")
        if int(cases) != planned:
            raise ValueError(f"line {number} reports {cases} cases, expected {planned} from {events}")
        count += planned
    return count


def revision(value):
    return f"`{value[:12]}`" if re.fullmatch(r"[a-fA-F0-9]{40}", value) else "unavailable"


def inspect_checks(root, steps, engine="", compiler=""):
    checks = {}
    errors = []
    for key, value in (("ENGINE_REV", engine), ("COMPILER_REV", compiler)):
        if revision(value) == "unavailable":
            errors.append(f"{key} must contain a full commit SHA")
    if not isinstance(steps, dict):
        errors.append("STEPS_JSON must contain a JSON object")
        steps = {}
    for key, description in CHECKS.items():
        step = steps.get(key)
        outcome = step.get("outcome") if isinstance(step, dict) else None
        if outcome is not None and (not isinstance(outcome, str) or outcome not in STATUS):
            outcome = "unknown"
        traces = {}
        # Traces contain planned counts printed before injection starts.
        # A failed or skipped step cannot verify any of its counts.
        if outcome != "success":
            errors.append(f"{key} has {outcome or 'missing'} outcome")
        else:
            for name, patterns in TRACES.get(key, {}).items():
                try:
                    traces[name] = fault_count(root / name, patterns)
                except ValueError as error:
                    traces[name] = None
                    errors.append(f"{key} in {name} has {error}")
        verified = sum(traces.values()) if traces and None not in traces.values() else None
        checks[key] = {"name": description, "outcome": outcome, "traces": traces, "verified_faults": verified}
    return {"engine": engine, "compiler": compiler, "checks": checks, "errors": errors,
            "passed": not errors, "verified_faults": sum(c["verified_faults"] or 0 for c in checks.values())}


def markdown(report, ci=False):
    rows = []
    counts = Counter()
    for check in report["checks"].values():
        outcome = check["outcome"]
        status = STATUS.get(outcome, "Not run" if outcome is None else "Unknown")
        faults = "—"
        if check["verified_faults"] is not None:
            faults = f"{check['verified_faults']:,}"
        elif check["traces"]:
            faults = " + ".join("Unavailable" if n is None else str(n) for n in check["traces"].values())
            if ci:
                status = "Failed"
        counts[status] += 1
        rows.append((status, f"| {status} | {check['name']} | {faults} |"))
    summary = " · ".join(f"{counts[label]} {label.lower()}" for label in (*STATUS.values(), "Not run", "Unknown")
                         if counts[label])
    if report["verified_faults"]:
        summary += f" · {report['verified_faults']:,} injected faults verified"
    lines = ["## Engine checks", "", f"**{summary}**", "",
             f"CrankBase {revision(report['engine'])} · Crank {revision(report['compiler'])}", ""]
    if ci and report["errors"]:
        lines += ["### Verification failed", "", *(f"- {error}" for error in report["errors"]), ""]
    lines += ["| Result | Check | Fault cases |", "| --- | --- | ---: |"]
    lines.extend(line for _, line in sorted(rows, key=lambda row: row[0] != "Failed"))
    return "\n".join(lines)


def render(root, steps, engine="", compiler=""):
    return markdown(inspect_checks(root, steps, engine, compiler))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--ci", action="store_true", help="require every check and complete recovery evidence")
    parser.add_argument("--receipt", type=Path)
    args = parser.parse_args()
    try:
        steps = json.loads(os.environ.get("STEPS_JSON", "{}"))
    except json.JSONDecodeError:
        steps = None
    report = inspect_checks(args.directory, steps, os.environ.get("ENGINE_REV", ""), os.environ.get("COMPILER_REV", ""))
    print(markdown(report, args.ci))
    if args.receipt:
        args.receipt.write_text(json.dumps(report, indent=2) + "\n")
    if args.ci and not report["passed"]:
        raise SystemExit(1)
