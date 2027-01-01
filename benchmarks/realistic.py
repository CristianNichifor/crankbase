# SPDX-License-Identifier: Apache-2.0
"""Collect and replay the deterministic mixed-column and skewed-access trials."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import re
from statistics import median
import subprocess
from time import perf_counter_ns

import realistic_model as model
import realistic_skew as skew


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def verify_stream(raw):
    cursor = 0
    for i, block in enumerate(model.blocks()):
        if raw[cursor:cursor + len(block)] != block:
            page, column = divmod(i, model.COLUMNS)
            raise ValueError(f"mixed data differs on page {page}, column {column}")
        cursor += len(block)
    require(cursor == len(raw), "trailing mixed data")
    require(sha256(raw).hexdigest() == model.summary()["sha256"], "mixed stream digest differs")


def collect(directory, engine, compiler):
    generator = directory / "realistic/program"
    index = directory / "key_index/program"
    runs = []
    for _ in range(4):
        start = perf_counter_ns()
        raw = subprocess.check_output([generator], timeout=120)
        runs.append(perf_counter_ns() - start)
        verify_stream(raw)
    access, trials = skew.collect(index)
    return dict(profile="realistic", schema=1, engine=engine, compiler=compiler,
                run_id=os.getenv("GITHUB_RUN_ID"), attempt=os.getenv("GITHUB_RUN_ATTEMPT"),
                platform=platform.platform(), heap_limit_bytes=1048576,
                binaries={p.parent.name: digest(p) for p in (generator, index)},
                mixed=model.summary(), generation_roundtrip_output_ns=runs,
                access=access, trials=trials)


def render(record, engine, compiler):
    require(record["profile"] == "realistic" and record["schema"] == 1, "wrong profile")
    for field, sha in (("engine", engine), ("compiler", compiler)):
        require(re.fullmatch("[0-9a-f]{40}", sha) and record[field] == sha, f"wrong {field}")
    for field, env in (("run_id", "GITHUB_RUN_ID"), ("attempt", "GITHUB_RUN_ATTEMPT")):
        if os.getenv(env):
            require(record[field] == os.environ[env], "wrong run identity")
    require(record["heap_limit_bytes"] == 1048576 and set(record["binaries"]) == {"realistic", "key_index"}
            and all(re.fullmatch("[0-9a-f]{64}", x) for x in record["binaries"].values()), "build identity")
    require(record["dirty"] == {"engine": False, "compiler": False}, "dirty source checkout")
    mixed = model.summary()
    access = skew.expected()
    for field, expected in (("mixed", mixed), ("access", access)):
        require(json.dumps(record[field], sort_keys=True) == json.dumps(expected, sort_keys=True),
                f"{field} differs from deterministic model")
    durations = record["generation_roundtrip_output_ns"]
    require(len(durations) == 4 and all(type(t) is int and t > 0 for t in durations), "mixed trials")
    order = [(i, name) for i in range(4) for name in
             (("uniform", "skewed") if i % 2 else ("skewed", "uniform"))]
    for trial, (i, name) in zip(record["trials"], order, strict=True):
        require(type(trial["trial"]) is int and trial["trial"] == i and trial["name"] == name, "trial order")
        require(all(type(trial[k]) is int and trial[k] > 0 for k in ("build_ns", "lookup_ns")), "timings")
    counts = mixed["counts"]
    numeric = mixed["numeric_raw_bytes"]
    total = mixed["encoded_payload_bytes"] + mixed["metadata_bytes"]
    lines = ["## Realistic profile · synthetic distributions", "",
             f"CrankBase `{engine[:12]}` · Crank `{compiler[:12]}` · 1 MiB tracked heap per native program",
             "", "### Mixed columns", "",
             "All 6,000 blocks across 1,024 rows and 1,500 columns matched the independent byte model.",
             f"Numeric blocks round-tripped through the adaptive codec. Sparse cells contained "
             f"{counts['null']:,} NULLs, {counts['categorical']:,} codes and {counts['variable']:,} strings.",
             "", "| Component | Bytes |", "| --- | ---: |",
             f"| Numeric input | {numeric:,} |",
             f"| Adaptive numeric blocks ({numeric / mixed['density_bytes']:.2f}×) | {mixed['density_bytes']:,} |",
             f"| UTF-8 data | {mixed['sparse_value_bytes']:,} |",
             f"| Null bitmaps | {mixed['bitmap_bytes']:,} |",
             f"| Variable offsets | {mixed['offset_bytes']:,} |",
             f"| Numeric size fields | {mixed['size_word_bytes']:,} |",
             f"| Modeled total with metadata | {total:,} |",
             "", f"Median generation, codec round trip, validation and raw output over four processes "
             f"took {median(durations)/1e6:.3f} ms. The byte total models blocks in memory. "
             "It excludes WAL, indexes and storage overhead.",
             "", "### Offline access · 1,000 initial keys and 2,000 updates", "",
             "| Pattern | Updates to newest 100 | Queries to newest 100 | FIFO hits / 2,000 | Build ms | Open + 2,000 queries ms |",
             "| --- | ---: | ---: | ---: | ---: | ---: |"]
    for row in access["scenarios"]:
        name = row["name"]
        trials = [t for t in record["trials"] if t["name"] == name]
        build, query = [median(t[k] for t in trials)/1e6 for k in ("build_ns", "lookup_ns")]
        lines.append(f"| {name} | {row['hot_updates']:,} | {row['hot_lookups']:,} | {row['fifo_hits']:,} | {build:.3f} | {query:.3f} |")
    lines += ["", "Medians cover four alternating trials with fresh processes and unflushed OS caches. "
              "Timed lookup includes full validation on open. The workload rebuilds an immutable index. "
              "It measures neither live update latency nor SQL execution.",
              "", f"Mixed stream SHA-256 `{mixed['sha256']}`"]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", required=True, choices=["realistic"])
    parser.add_argument("--engine", required=True)
    parser.add_argument("--compiler", required=True)
    parser.add_argument("--receipt", type=Path, required=True)
    args = parser.parse_args()
    print(render(json.loads(args.receipt.read_text()), args.engine, args.compiler))
    print(f"\nReceipt SHA-256 `{digest(args.receipt)}`")


if __name__ == "__main__":
    main()
