# SPDX-License-Identifier: Apache-2.0
"""Replay three bounded SQL workloads before comparing their latencies."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re

import htap

ENGINES = ("crankbase", "postgres", "clickhouse")


def unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate receipt key")
    return obj


def report(directory, revision, compiler, run, attempt):
    for value in (revision, compiler):
        if not re.fullmatch("[0-9a-f]{40}", value):
            raise ValueError("invalid revision")
    if not all(re.fullmatch("[1-9][0-9]*", v) for v in (run, attempt)):
        raise ValueError("invalid run identity")
    files = {f"{engine}.json" for engine in ENGINES}
    if {p.name for p in directory.iterdir()} != files:
        raise ValueError("expected exactly one receipt per engine")
    rows, evidence = [], []
    schedule = None
    for engine in ENGINES:
        raw = (directory / f"{engine}.json").read_bytes()
        record = json.loads(raw, object_pairs_hook=unique)
        for key, value in dict(engine=engine, profile="hosted", revision=revision,
                               compiler_sha=compiler, run_id=run, run_attempt=attempt).items():
            if record[key] != value:
                raise ValueError(f"{engine} has wrong {key}")
        summary = htap.replay(record)
        workload = record["workload"]
        if schedule is None:
            schedule = workload
        if workload != schedule:
            raise ValueError("different workload schedules")
        if min(summary["verified"], summary["overlapping_analytical"], summary["triple_overlap_ns"]) <= 0:
            raise ValueError(f"missing concurrent visibility evidence for {engine}")
        for stream in ("write", "analytical", "verify_write", "verify_read"):
            values = summary[stream]
            lat = values["scheduled_to_reply"]
            times = [lat[k + "_ns"] / 1e6 for k in ("p50", "p95", "p99", "max")]
            rows.append(f"| {engine} | {stream} | {values['count']} | " +
                        " | ".join(f"{n:.3f}" for n in times) +
                        f" | {values['send_to_reply']['p99_ns']/1e6:.3f} |")
        evidence.append(f"**{engine}** passed {summary['verified']} visibility checks. "
                        f"Three streams overlapped for {summary['triple_overlap_ns']/1e6:.3f} ms "
                        f"with {summary['overlapping_analytical']} overlapping analytical requests.\n\n"
                        f"Receipt SHA-256 `{hashlib.sha256(raw).hexdigest()}`")
    return "\n".join([
        "## Concurrent SQL on a bounded key set", "",
        f"Engine `{revision}` · compiler `{compiler}` · run {run} · attempt {attempt}", "",
        f"Workload `{json.dumps(schedule, sort_keys=True)}`", "",
        "Each engine ran separately on this runner. Times are milliseconds from the scheduled start. "
        "The final column starts at dispatch. Small sample percentiles can equal the maximum.", "",
        "| Engine | Stream | Samples | p50 | p95 | p99 | Max | Dispatch p99 |",
        "|---|---|---:|---:|---:|---:|---:|---:|", *rows, "",
        *[line + "\n" for line in evidence],
        "CrankBase uses an experimental sparse journal with implicit zeros. PostgreSQL uses a "
        "mixed integer schema and synchronous commits. ClickHouse waits for local mutations "
        "over HTTP with different durability settings. Protocols, storage and update costs differ. "
        "These measurements cannot establish equivalent durability or full-scale HTAP performance."
    ])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--compiler-sha", required=True)
    args = parser.parse_args()
    print(report(args.directory, args.revision, args.compiler_sha,
                 os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_RUN_ATTEMPT"]))
