# SPDX-License-Identifier: Apache-2.0
"""Collect and replay the deterministic mixed-column and skewed-access trials."""

import argparse
from hashlib import sha256
from itertools import permutations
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


def verify_stream(raw, *, packed=False, compact=False):
    cursor = 0
    for i, block in enumerate(model.blocks(packed=packed, compact=compact)):
        if raw[cursor:cursor + len(block)] != block:
            page, column = divmod(i, model.COLUMNS)
            raise ValueError(f"mixed data differs on page {page}, column {column}")
        cursor += len(block)
    require(cursor == len(raw), "trailing mixed data")
    require(sha256(raw).hexdigest() == model.summary()["compact_sha256" if compact else "packed_sha256" if packed else "sha256"], "mixed stream digest differs")


def collect(directory, engine, compiler):
    raw = directory / "realistic/program"
    packed = directory / "realistic_packed/program"
    index = directory / "key_index/program"
    compact = directory / "realistic_compact/program"
    streams = (raw, packed, compact)
    durations = {p: [] for p in streams}
    peak = {}
    for order in permutations(streams):
        for program in order:
            start = perf_counter_ns()
            output = subprocess.check_output([program], timeout=120)
            durations[program].append(perf_counter_ns() - start)
            verify_stream(output, packed=program == packed, compact=program == compact)
    # Use a separate verified process so the timing wrapper never enters
    # the six elapsed samples. The oracle runs in the parent.
    for program in streams:
        rss = directory / "stream-rss.txt"
        output = subprocess.check_output(["/usr/bin/time", "-f", "%M", "-o", rss, program], timeout=120)
        verify_stream(output, packed=program == packed, compact=program == compact)
        peak[program.parent.name] = int(rss.read_text())
    access, trials = skew.collect(index)
    return dict(profile="realistic", schema=3, engine=engine, compiler=compiler,
                run_id=os.getenv("GITHUB_RUN_ID"), attempt=os.getenv("GITHUB_RUN_ATTEMPT"),
                platform=platform.platform(), heap_limit_bytes=1048576,
                binaries={p.parent.name: digest(p) for p in (*streams, index)},
                mixed=model.summary(), generation_roundtrip_output_ns=durations[raw],
                packed_roundtrip_output_ns=durations[packed],
                compact_roundtrip_output_ns=durations[compact], stream_peak_rss_kib=peak,
                access=access, trials=trials)


def baseline(mixed):
    # Reconstruct the original verification stream accounting from the
    # same generated cells. Its offsets were already included in metadata.
    result = {k: v for k, v in mixed.items() if not k.startswith(("previous_", "packed_", "compact_"))}
    result["metadata_bytes"] += mixed["previous_offset_bytes"] - mixed["offset_bytes"]
    result.update(offset_bytes=mixed["previous_offset_bytes"], wire_bytes=mixed["previous_wire_bytes"],
                  sha256=mixed["previous_sha256"])
    return result


def render(record, engine, compiler):
    version = record["schema"]
    require(record["profile"] == "realistic" and type(version) is int and version in (1, 2, 3), "wrong profile")
    has_packed = version >= 2
    for field, sha in (("engine", engine), ("compiler", compiler)):
        require(re.fullmatch("[0-9a-f]{40}", sha) and record[field] == sha, f"wrong {field}")
    for field, env in (("run_id", "GITHUB_RUN_ID"), ("attempt", "GITHUB_RUN_ATTEMPT")):
        if os.getenv(env):
            require(record[field] == os.environ[env], "wrong run identity")
    programs = {"realistic", "key_index"}
    if has_packed:
        programs.add("realistic_packed")
    repeats = 6 if version == 3 else 4
    if version == 3:
        programs.add("realistic_compact")
        peak = record["stream_peak_rss_kib"]
        require(set(peak) == programs - {"key_index"} and
                all(type(v) is int and v > 0 for v in peak.values()), "stream RSS")
        compact_times = record["compact_roundtrip_output_ns"]
        require(len(compact_times) == repeats and all(type(t) is int and t > 0 for t in compact_times), "compact trials")
    require(record["heap_limit_bytes"] == 1048576 and set(record["binaries"]) == programs
            and all(re.fullmatch("[0-9a-f]{64}", x) for x in record["binaries"].values()), "build identity")
    require(record["dirty"] == {"engine": False, "compiler": False}, "dirty source checkout")
    mixed = model.summary()
    if not has_packed:
        mixed = baseline(mixed)
    elif version == 2:
        mixed = {k: v for k, v in mixed.items() if not k.startswith("compact_")}
    access = skew.expected()
    for field, expected in (("mixed", mixed), ("access", access)):
        require(json.dumps(record[field], sort_keys=True) == json.dumps(expected, sort_keys=True),
                f"{field} differs from deterministic model")
    durations = record["generation_roundtrip_output_ns"]
    require(len(durations) == repeats and all(type(t) is int and t > 0 for t in durations), "mixed trials")
    if has_packed:
        packed_times = record["packed_roundtrip_output_ns"]
        require(len(packed_times) == repeats and all(type(t) is int and t > 0 for t in packed_times), "packed trials")
        require(mixed["packed_bytes"] == mixed["encoded_payload_bytes"] + mixed["metadata_bytes"], "packed size")
    order = [(i, name) for i in range(4) for name in
             (("uniform", "skewed") if i % 2 else ("skewed", "uniform"))]
    for trial, (i, name) in zip(record["trials"], order, strict=True):
        require(type(trial["trial"]) is int and trial["trial"] == i and trial["name"] == name, "trial order")
        require(all(type(trial[k]) is int and trial[k] > 0 for k in ("build_ns", "lookup_ns")), "timings")
        if has_packed:
            parts = [trial[k] for k in ("open_ns", "warm_lookup_ns", "exit_ns")]
            require(all(type(t) is int and t >= 0 for t in parts) and parts[0] and parts[1]
                    and sum(parts) == trial["lookup_ns"], "lookup phase accounting")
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
             f"| All metadata including offsets | {mixed['metadata_bytes']:,} |",
             f"| Raw verification stream | {mixed['wire_bytes']:,} |"]
    if has_packed:
        lines += [f"| Original u64 offsets | {mixed['previous_offset_bytes']:,} |",
                  f"| Bytes saved with u16 offsets | {mixed['previous_offset_bytes'] - mixed['offset_bytes']:,} |",
                  f"| Packed stream including metadata | {total:,} |",
                  "", f"Packed stream SHA-256 `{mixed['packed_sha256']}`",
                  "", f"Packed output median {median(packed_times)/1e6:.3f} ms over {repeats} trials."]
    else:
        lines.append(f"| Modeled total with metadata | {total:,} |")
    if version == 3:
        size = mixed["compact_bytes"]
        require(size == mixed["encoded_payload_bytes"] + mixed["compact_metadata_bytes"], "compact size")
        lines += ["", "### Compact stream · same values", "",
                  "| Component | Bytes |", "| --- | ---: |",
                  f"| Mode bytes | {mixed['compact_mode_bytes']:,} |",
                  f"| Mixed bitmaps | {mixed['compact_bitmap_bytes']:,} |",
                  f"| Non-NULL lengths | {mixed['compact_length_bytes']:,} |",
                  f"| Numeric sizes | {mixed['size_word_bytes']:,} |",
                  f"| Total metadata | {mixed['compact_metadata_bytes']:,} |",
                  f"| Compact stream including metadata | {size:,} |",
                  "", f"Logical to compact ratio {mixed['logical_bytes']/size:.3f}×. "
                  f"Median output {median(compact_times)/1e6:.3f} ms.",
                  f"Compact SHA-256 `{mixed['compact_sha256']}`",
                  "", "Peak RSS in KiB from one additional verified process per stream.",
                  " · ".join(f"{name} {peak[name]:,}" for name in sorted(peak))]
    lines += ["", f"Raw output median {median(durations)/1e6:.3f} ms. Output timings include generation, "
              "codec round trip, validation and process I/O. Sizes exclude WAL, indexes and storage overhead.",
              "", "### Offline access · 1,000 initial keys and 2,000 updates", ""]
    if has_packed:
        lines += ["| Pattern | Hot updates | Hot queries | FIFO hits / 2,000 | Build ms | Open + validate ms | Warm batch ms | Total process ms |",
                  "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    else:
        lines += ["| Pattern | Hot updates | Hot queries | FIFO hits / 2,000 | Build ms | Total lookup process ms |",
                  "| --- | ---: | ---: | ---: | ---: | ---: |"]
    for row in access["scenarios"]:
        name = row["name"]
        trials = [t for t in record["trials"] if t["name"] == name]
        build, query = [median(t[k] for t in trials)/1e6 for k in ("build_ns", "lookup_ns")]
        phases = ""
        if has_packed:
            opened, warm = [median(t[k] for t in trials)/1e6 for k in ("open_ns", "warm_lookup_ns")]
            phases = f" {opened:.3f} | {warm:.3f} |"
        lines.append(f"| {name} | {row['hot_updates']:,} | {row['hot_lookups']:,} | {row['fifo_hits']:,} | {build:.3f} |{phases} {query:.3f} |")
    lines += ["", "Hot means the newest 100 keys. Medians cover four alternating trials with fresh processes and unflushed OS caches. "
              "Total lookup time includes full validation on open, 2,000 point reads and exit. "
              "These are batch measurements. No live SQL or commit latency is measured."]
    if has_packed:
        lines.append("The warm batch starts at readiness with an empty FIFO and includes pipe I/O. Independent phase medians need not sum to the total median.")
    lines += ["", f"Raw stream SHA-256 `{mixed['sha256']}`"]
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
