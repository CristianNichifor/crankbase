# SPDX-License-Identifier: Apache-2.0
"""Validate benchmark evidence and render a concise GitHub Markdown summary."""

import argparse
import json
import math
import os
from pathlib import Path
import re
import statistics

if __package__:
    from .column import FLAGS, PAGE_BYTES, PROFILES
    from .oracle import COLUMNS, INVALID_INPUTS, VALID_ROWS, expected
else:
    from column import FLAGS, PAGE_BYTES, PROFILES
    from oracle import COLUMNS, INVALID_INPUTS, VALID_ROWS, expected

PEER_NAMES = {"engine", "c", "rust"}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def integer(value, label, minimum=0):
    require(type(value) is int and value >= minimum, f"{label} must be an integer >= {minimum}")
    return value


def finite_number(value, label, minimum=0):
    require(type(value) in (int, float) and math.isfinite(value) and value >= minimum,
            f"{label} must be a finite number >= {minimum}")
    return float(value)


def close(actual, expected_value, label):
    require(math.isclose(float(actual), float(expected_value), rel_tol=1e-6, abs_tol=1e-9),
            f"{label} is inconsistent: got {actual}, expected {expected_value}")


def validate_timing(metrics, logical_bytes, label):
    elapsed_ns = integer(metrics.get("elapsed_ns"), f"{label}.elapsed_ns", 1)
    elapsed_ms = finite_number(metrics.get("elapsed_ms"), f"{label}.elapsed_ms", 0)
    gb_s = finite_number(metrics.get("effective_gb_s"), f"{label}.effective_gb_s", 0)
    mb_s = finite_number(metrics.get("effective_mb_s"), f"{label}.effective_mb_s", 0)
    close(elapsed_ms, elapsed_ns / 1_000_000, f"{label}.elapsed_ms")
    close(gb_s, logical_bytes / elapsed_ns, f"{label}.effective_gb_s")
    close(mb_s, logical_bytes * 1_000 / elapsed_ns, f"{label}.effective_mb_s")
    rss = integer(metrics.get("peak_rss_kib"), f"{label}.peak_rss_kib", 1)
    require(type(metrics.get("rss_below_5_mib")) is bool,
            f"{label}.rss_below_5_mib must be boolean")
    require(metrics["rss_below_5_mib"] == (rss < 5 * 1024),
            f"{label}.rss_below_5_mib does not match peak RSS")
    return elapsed_ns, gb_s, rss


def expected_case_rows(rows):
    cases = [count for count in VALID_ROWS if count <= rows]
    if rows not in cases:
        cases.append(rows)
    return cases


def validate_evidence(data):
    require(isinstance(data, dict), "evidence must be a JSON object")
    profile = data.get("profile")
    require(profile in PROFILES, "unknown benchmark profile")
    rows = integer(data.get("rows"), "rows", 1)
    require(rows == PROFILES[profile], f"rows do not match profile {profile}")
    logical_bytes = integer(data.get("logical_bytes"), "logical_bytes", 1)
    require(logical_bytes == rows * COLUMNS * 8, "logical_bytes does not match rows × columns × 8")

    page_bytes = integer(data.get("page_bytes"), "page_bytes", 1)
    heap_limit = integer(data.get("heap_limit_bytes"), "heap_limit_bytes", 1)
    require(page_bytes == PAGE_BYTES, "page_bytes does not match the 256 × 1500 × 8 layout")
    require(heap_limit == page_bytes, "heap_limit_bytes must equal one page")
    flags = data.get("flags")
    require(isinstance(flags, list) and "--memory-limit" in flags,
            "compiler flags must record the memory limit")
    flag_index = flags.index("--memory-limit")
    require(flag_index + 1 < len(flags) and str(flags[flag_index + 1]) == str(heap_limit),
            "compiler flags memory limit does not match heap_limit_bytes")
    require(integer(data.get("chunks"), "chunks", 1) == (rows + 65_535) // 65_536,
            "chunk count does not match rows")
    require(integer(data.get("pages"), "pages", 1) == (rows + 255) // 256,
            "page count does not match rows")
    require(integer(data.get("engine_threads"), "engine_threads", 1) == 1,
            "engine_threads must be one")

    control = data.get("heap_control")
    require(isinstance(control, dict), "heap_control is missing")
    control_limit = integer(control.get("limit_bytes"), "heap_control.limit_bytes", 1)
    require(control_limit == heap_limit - 1,
            "heap control must be exactly one byte below the configured heap limit")
    require(integer(control.get("rows"), "heap_control.rows", 1) == 1,
            "heap control must use one row")
    require(integer(control.get("exit"), "heap_control.exit", 0) == 1,
            "below-limit heap control must exit 1")

    compiler = data.get("compiler")
    builds = data.get("builds")
    require(isinstance(compiler, dict) and isinstance(compiler.get("commit"), str),
            "compiler revision is missing")
    require(type(compiler.get("dirty")) is bool, "compiler dirty flag is missing")
    require(isinstance(builds, dict) and isinstance(builds.get("engine"), dict),
            "engine build evidence is missing")
    engine = builds["engine"]
    require(isinstance(engine.get("commit"), str) and type(engine.get("dirty")) is bool,
            "engine revision is missing")
    engine_metrics = validate_timing(engine, logical_bytes, "builds.engine")

    verified = data.get("verified")
    require(isinstance(verified, dict), "verified oracle outputs are missing")
    want_keys = {str(count) for count in expected_case_rows(rows)}
    require(set(verified) == want_keys, "verified row cases do not match the selected profile")
    for count in expected_case_rows(rows):
        expected_lines = expected(count).decode("ascii").splitlines()
        require(verified[str(count)] == expected_lines,
                f"scan output for {count} rows does not match the independent oracle")

    peer_stats = None
    peers = data.get("peers")
    if peers is not None:
        require(isinstance(peers, dict), "peers must be a JSON object")
        rounds = peers.get("rounds")
        require(isinstance(rounds, list) and len(rounds) in (3, 6),
                "peer evidence must contain three or six rounds")
        require(isinstance(peers.get("scope"), str) and peers["scope"],
                "peer timing scope is missing")
        samples = {name: [] for name in PEER_NAMES}
        for number, round_data in enumerate(rounds, 1):
            require(isinstance(round_data, list), f"peer round {number} is invalid")
            require({item.get("build") for item in round_data if isinstance(item, dict)} == PEER_NAMES,
                    f"peer round {number} must contain engine, c, and rust exactly once")
            require(len(round_data) == len(PEER_NAMES), f"peer round {number} has extra entries")
            for item in round_data:
                name = item["build"]
                elapsed_ns, gb_s, rss = validate_timing(item, logical_bytes,
                                                         f"peers.rounds[{number}].{name}")
                samples[name].append((elapsed_ns / 1_000_000, gb_s, rss))
        orders = {tuple(item["build"] for item in row) for row in rounds}
        require(len(orders) == len(rounds), "duplicate peer order")
        peer_stats = {
            name: tuple(statistics.median(sample[index] for sample in samples[name])
                        for index in range(3))
            for name in sorted(PEER_NAMES)
        }

    return {
        "profile": profile,
        "rows": rows,
        "logical_bytes": logical_bytes,
        "compiler": compiler["commit"],
        "engine": engine["commit"],
        "elapsed_ms": engine_metrics[0] / 1_000_000,
        "gb_s": engine_metrics[1],
        "rss_kib": engine_metrics[2],
        "heap_bytes": heap_limit,
        "peers": peer_stats,
        "peer_rounds": len(peers["rounds"]) if peers is not None else 0,
    }


def sha256(value, label):
    require(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value),
            f"invalid SHA-256 for {label}")


def validate_current(data, engine, compiler, peers):
    """Check current hosted receipts against resolved checkout SHAs before publication."""
    def checkout(source, revision, label):
        require(isinstance(revision, str) and re.fullmatch(r"[0-9a-f]{40}", revision)
                and isinstance(source, dict) and source.get("commit") == revision
                and source.get("dirty") is False, f"{label} checkout is dirty or mismatched")

    # Reuse the archived report's oracle, timing and peer-order checks.
    render(data)
    build = data["builds"]["engine"]
    checkout(build, engine, "engine")
    checkout(data["compiler"], compiler, "compiler")
    require(data["flags"] == FLAGS, "unexpected engine flags")
    require(integer(data.get("invalid_cases"), "invalid_cases") == len(INVALID_INPUTS),
            "incomplete invalid input checks")
    integer(build.get("bytes"), "engine bytes", 1)
    sha256(build.get("sha256"), "engine")
    sha256(data["heap_control"].get("sha256"), "heap control")
    require(build["sha256"] != data["heap_control"]["sha256"], "heap control reused engine binary")
    timing = data.get("timing")
    require(isinstance(timing, dict), "missing instrumented scan")
    checkout(timing.get("engine"), engine, "timed engine")
    checkout(timing.get("compiler"), compiler, "timed compiler")
    sha256(timing.get("binary_sha256"), "timed engine")
    integer(timing.get("binary_bytes"), "timed engine bytes", 1)
    integer(timing.get("build_ns"), "timed build_ns", 1)

    if peers is None:
        require("peers" not in data, "unexpected peer measurements")
        return
    comparison = data.get("peers")
    require(isinstance(comparison, dict) and len(comparison["rounds"]) == 6,
            "missing balanced peers")
    checkout(comparison.get("source"), peers, "peers")
    flags = {"c": ["-std=c11", "-O3", "-Wall", "-Wextra"],
             "rust": ["--edition=2021", "-C", "opt-level=3", "-C", "overflow-checks=yes"]}
    builds = comparison.get("builds")
    require(isinstance(builds, dict) and set(builds) == set(flags), "missing peer builds")
    for name, options in flags.items():
        peer = builds[name]
        require(isinstance(peer, dict) and peer.get("flags") == options, f"unexpected {name} flags")
        require(isinstance(peer.get("compiler"), str) and peer["compiler"].strip(),
                f"missing {name} compiler")
        integer(peer.get("bytes"), f"{name} bytes", 1)
        sha256(peer.get("sha256"), name)
        sha256(peer.get("source_sha256"), f"{name} source")


def validate_latency(data):
    require(isinstance(data, dict), "row latency evidence must be a JSON object")
    percentiles = data.get("nearest_rank_percentiles_ns")
    require(isinstance(percentiles, dict), "row latency percentiles are missing")
    raw = data.get("durations_ns")
    require(isinstance(raw, dict) and data.get("commits") == 128,
            "expected the 128-commit Row sample")
    result = {}
    for metric in ("write", "fresh_read", "exact_retry"):
        sample = percentiles.get(metric)
        require(isinstance(sample, dict), f"row latency {metric} percentiles are missing")
        values = [integer(sample.get(key), f"row latency {metric}.{key}", 1)
                  for key in ("p50", "p95", "p99")]
        require(values[0] <= values[1] <= values[2],
                f"row latency {metric} percentiles are not ordered")
        durations = raw.get(metric)
        require(isinstance(durations, list) and len(durations) == data["commits"],
                f"missing raw durations for {metric}")
        ordered = sorted(integer(x, metric, 1) for x in durations)
        require(values == [ordered[math.ceil(p * len(ordered) / 100) - 1] for p in (50, 95, 99)],
                f"row latency {metric} disagrees with raw durations")
        result[metric] = tuple(value / 1_000_000 for value in values)
    scope = data.get("scope")
    require(isinstance(scope, str) and scope, "row latency scope is missing")
    return result, scope


def render(evidence, latency=None):
    summary = validate_evidence(evidence)
    lines = [
        f"## Column benchmark · {summary['profile']}",
        "",
        f"Generated {summary['rows']:,} rows × {COLUMNS:,} columns "
        f"({summary['logical_bytes']:,} logical bytes).",
        "Timing includes startup, generation, filtering, aggregation and output.",
        "",
        "| Elapsed (ms) | Effective GB/s | Peak RSS (KiB) | Crank heap limit (bytes) |",
        "| ---: | ---: | ---: | ---: |",
        f"| {summary['elapsed_ms']:.3f} | {summary['gb_s']:.3f} | "
        f"{summary['rss_kib']:,} | {summary['heap_bytes']:,} |",
        "",
        "The one-byte-below-page heap control rejected the one-row scan.",
        f"Engine `{summary['engine']}` · compiler `{summary['compiler']}`",
    ]
    if "timing" in evidence:
        if __package__:
            from .timed import render as render_timing
        else:
            from timed import render as render_timing
        timing = evidence["timing"]
        require(timing["engine"]["commit"] == summary["engine"] and
                timing["compiler"]["commit"] == summary["compiler"] and
                timing["flags"] == evidence["flags"] and timing["profile"] == summary["profile"]
                and timing["rows"] == summary["rows"], "timed and original runs differ")
        lines.extend(["", "### Where the time goes", "",
                      "A second process times each page. Scan includes filtering and checked aggregation "
                      "on freshly generated data. Loop time includes clock and bookkeeping overhead.", "",
                      render_timing(timing, summary["logical_bytes"]).rstrip()])
    if summary["peers"] is not None:
        lines.extend(["", f"## Peer medians ({summary['peer_rounds']} rounds)", "",
                      "Elapsed and throughput "
                      "medians are calculated separately.", "",
                      "| Build | Median elapsed (ms) | Median effective GB/s | Median peak RSS (KiB) |",
                      "| --- | ---: | ---: | ---: |"])
        for name in ("engine", "c", "rust"):
            elapsed, rate, rss = summary["peers"][name]
            label = {"engine": "CrankBase", "c": "C", "rust": "Rust"}[name]
            lines.append(f"| {label} | {elapsed:.3f} | {rate:.3f} | {rss:g} |")
        lines.extend(["", "All builds process the same input. Only CrankBase uses the Crank heap limit."])
    if latency is not None:
        require(latency.get("engine", {}).get("commit") == summary["engine"] and
                latency.get("compiler", {}).get("commit") == summary["compiler"],
                "Row and Column revisions differ")
        row_stats, scope = validate_latency(latency)
        lines.extend(["", "## Row store latency", "",
                      "Nearest-rank percentiles for 128 commits, each in a fresh native process.",
                      "", "| Operation | p50 (ms) | p95 (ms) | p99 (ms) |",
                      "| --- | ---: | ---: | ---: |"])
        labels = {"write": "Write", "fresh_read": "Fresh read", "exact_retry": "Exact retry"}
        for name in ("write", "fresh_read", "exact_retry"):
            p50, p95, p99 = row_stats[name]
            lines.append(f"| {labels[name]} | {p50:.3f} | {p95:.3f} | {p99:.3f} |")
        lines.extend(["", scope])
    return "\n".join(lines) + "\n"


def render_snapshot(data, evidence):
    require(data["engine"]["commit"] == evidence["builds"]["engine"]["commit"] and
            data["compiler"]["commit"] == evidence["compiler"]["commit"] and
            data["profile"] == evidence["profile"], "snapshot and scan revisions or profiles differ")
    if __package__:
        from .mvp import PROFILES as initial_rows, projected
    else:
        from mvp import PROFILES as initial_rows, projected

    dataset = data["dataset"]
    rows = evidence["rows"]
    width = COLUMNS * 8
    batches = [rows - 1, 1]
    require(initial_rows.get(data["profile"]) == batches[0] and dataset.get("batch_rows") == batches
            and dataset.get("batch_ids") == [1, 2] and dataset.get("columns") == COLUMNS
            and dataset.get("logical_bytes") == rows * width and data.get("input_bytes") == rows * width + 40,
            "snapshot shape differs from scan")
    snapshots = data.get("snapshots")
    require(isinstance(snapshots, dict) and set(snapshots) == {"load", "append", "retry"},
            "missing snapshot records")
    require(snapshots["append"] == snapshots["retry"], "retry changed snapshot")
    files = {}
    for generation, stage in enumerate(("load", "append"), 1):
        files["MANIFEST"] = 72 + 32 * generation
        files[f"s{generation:016x}"] = 80 + ((batches[generation - 1] + 255) // 256) * PAGE_BYTES
        record = snapshots[stage]
        require(isinstance(record, dict) and record.get("files") == files
                and record.get("snapshot_bytes") == sum(files.values())
                and integer(record.get("generation"), "generation") == generation,
                f"incorrect {stage} snapshot layout")
        sha256(record.get("manifest_sha256"), f"{stage} manifest")
    require(snapshots["load"]["manifest_sha256"] != snapshots["append"]["manifest_sha256"],
            "append did not change manifest")

    pinned = data.get("pinned_reader")
    require(isinstance(pinned, dict) and pinned.get("generation") == 1
            and pinned.get("verified_rows_after_append") == batches[0]
            and pinned.get("stdout") == expected(batches[0]).decode(), "incorrect pinned reader result")

    # Preserve the order as well as the results. A retry scan must follow the actual retry.
    answers = {"generate": ""}
    columns = (0, 1, COLUMNS - 1)
    for operation, reply, phase, count in (("load", "1\n", "reopen", batches[0]),
                                           ("append_discard_ack", None, "before_retry", rows),
                                           ("retry_append", "2\n", "after_retry", rows)):
        answers[operation] = reply
        answers[f"{phase}_{count}_checksum"] = expected(count).decode()
        for column in columns:
            answers[f"{phase}_{count}_projection_{column}"] = projected(count, column).decode()
    answers["excluded_load"] = "1\n"
    for column in columns:
        answers[f"excluded_projection_{column}"] = f"256\n0\n0\n256\n0\n{256 * (COLUMNS - 1)}\n"
    require([sample.get("stage") for sample in data["samples"]] == list(answers),
            "missing or misordered snapshot stages")
    samples = {sample["stage"]: sample for sample in data["samples"]}
    for name, sample in samples.items():
        require("stdout" in sample and sample["stdout"] == answers[name],
                f"snapshot {name} differs from oracle")
        integer(sample.get("elapsed_ns"), name, 1)
        integer(sample.get("peak_rss_kib"), name, 1)
    lines = ["## Persisted Column snapshot", "",
             "Fresh processes include startup and exit. Reads include reopen and verification. "
             "Filesystem cache state is uncontrolled.", "",
             "| Operation | Rows | Wall (ms) | Logical GB/s | Peak RSS (KiB) |",
             "| --- | ---: | ---: | ---: | ---: |"]
    for label, key, count in (("Load and sync", "load", batches[0]),
                              ("Reopen and scan", f"reopen_{batches[0]}_checksum", batches[0]),
                              ("After append", f"before_retry_{rows}_checksum", rows),
                              ("After retry", f"after_retry_{rows}_checksum", rows)):
        sample = samples[key]
        ns, rss = sample["elapsed_ns"], sample["peak_rss_kib"]
        lines.append(f"| {label} | {count:,} | {ns / 1e6:.3f} | {count * width / ns:.3f} | {rss:,} |")
    lines.extend(["", "Retry preserved the manifest digest, generation and file lengths. "
                  "Reopened checksums match the independent model.", ""])
    return "\n".join(lines)


def render_recovery(label, trace):
    lines = trace.splitlines()
    prefixes = {"Row": ("row first", "row second"), "Column": ("generation=1", "generation=2")}
    counts = []
    for prefix in prefixes[label]:
        matching = [line for line in lines if line.startswith(prefix + " events=")]
        require(len(matching) == 1, f"incomplete {label} recovery sweep")
        counts.append(integer(int(matching[0].split(" cases=")[-1]), "fault cases", 1))
    return f"\n- {label} recovery passed {sum(counts)} injected fault cases.\n"


def load_json(path):
    try:
        with path.open(encoding="utf-8") as source:
            return json.load(source)
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"cannot read {path}: {error}") from error


CHUNK_FILES = ("row-store/latency.json", "row-store/session.json", "mvp.json",
               "appends.json", "ingest.json", "widths.json", "writers.json")


def render_directory(directory, ci=False):
    evidence = load_json(directory / "evidence.json")
    profile = evidence["profile"]
    if ci:
        require("timing" in evidence, "missing instrumented scan")
        if profile == "chunk":
            require("peers" in evidence and len(evidence["peers"]["rounds"]) == 6,
                    "missing balanced peers")
            for name in CHUNK_FILES:
                require((directory / name).is_file(), f"missing {name}")

    engine = evidence["builds"]["engine"]
    compiler = evidence["compiler"]["commit"]

    def receipt(name):
        data = load_json(directory / name)
        # Width runs record the workflow SHAs directly, other tools record revision objects.
        revisions = (data["engine"], data["compiler"])
        if name != "widths.json":
            revisions = tuple(r["commit"] for r in revisions)
        require(revisions == (engine["commit"], compiler), f"{name} and scan revisions differ")
        return data

    latency = receipt("row-store/latency.json") if (directory / "row-store/latency.json").exists() else None
    sections = [("Generated scan, build settings and controls", render(evidence, latency))]
    lines = [f"## CrankBase benchmark · {profile}", "",
             f"{evidence['rows']:,} rows × {COLUMNS:,} columns · {evidence['logical_bytes']:,} logical bytes · "
             "one scan thread · "
             f"{evidence.get('cpu', evidence.get('machine', 'CPU unknown'))}",
             "", f"CrankBase `{engine['commit'][:12]}` · Crank `{compiler[:12]}`", "",
             "Generated scans reuse one page in memory. Rates use logical bytes per second. "
             "Peak RSS covers the whole process. The heap limit covers Crank allocations.", "",
             "| Measurement | Result | Scope |", "| --- | ---: | --- |",
             f"| Generated scan | {engine['effective_gb_s']:.3f} GB/s | "
             f"{engine['elapsed_ms']:,.3f} ms including startup, generation and output |",
             f"| Peak RSS | {engine['peak_rss_kib']/1024:.2f} MiB | "
             f"Generated scan with a heap limit of {evidence['heap_limit_bytes']:,} bytes |"]
    if "timing" in evidence:
        timing = evidence["timing"]
        lines.append(f"| Scan only | {timing['scan_only_gb_s']:.3f} GB/s | "
                     f"{timing['scan_only_ns']/1e6:,.3f} ms on freshly generated pages in a separate run |")

    if (directory / "mvp.json").exists():
        mvp = receipt("mvp.json")
        sections.append(("Durable load, reopen and retry", render_snapshot(mvp, evidence)))
        scan = next(s for s in mvp["samples"] if s["stage"] == f"after_retry_{evidence['rows']}_checksum")
        lines.append(f"| Persisted scan | {scan['elapsed_ns']/1e6:,.3f} ms | "
                     "Fresh process, reopen and full verification after retry |")

    if (directory / "ingest.json").exists():
        if __package__:
            from .ingest import render as render_ingest
        else:
            from ingest import render as render_ingest
        ingest = receipt("ingest.json")
        require(ingest["profile"] == profile, "ingest and scan profiles differ")
        sections.append(("Indexed snapshot preparation", render_ingest(ingest)))
        for mode, label in (("integrated", "Index during load"), ("nibble", "Original CRC during load"),
                            ("standalone", "Index after load")):
            runs = [r for r in ingest["runs"] if r["mode"] == mode]
            if not runs:
                continue
            duration = statistics.median(r["prepare_ns"] for r in runs)
            lines.append(f"| {label} | {duration/1e6:,.3f} ms | "
                         "Two durable batches including index creation, median of two trials |")

            if mode == "integrated":
                first = statistics.median(r["samples"][-2]["elapsed_ns"] for r in runs)
                lines.append(f"| First indexed projection | {first/1e6:,.3f} ms | "
                             "Key and last column after load, no query warm-up, OS cache uncontrolled |")

    if (directory / "writers.json").exists():
        if __package__:
            from .writers import groups, render as render_writers
        else:
            from writers import groups, render as render_writers
        writers = receipt("writers.json")
        sections.append(("Column sessions, automatic commits and Hybrid storage", render_writers(writers)))
        col = writers["column"]
        replies = writers["row"]["automatic"]["sequences"]
        tail = writers["hybrid"][0]
        lines.extend([f"| Column session reads | {col['column']['file_bytes_read']:,} B | "
                      f"Four appends vs {col['loader']['file_bytes_read']:,} B in fresh processes |",
                      f"| Automatic Row commits | {groups(replies, 16)} | {len(replies)} pipelined requests |",
                      f"| Hybrid single row | {tail['wal_bytes']:,} B | WAL plus a separate "
                      f"{tail['manifest_bytes']} B manifest, 1,500 columns |"])

    if (directory / "widths.json").exists():
        if __package__:
            from .widths import render as render_widths
        else:
            from widths import render as render_widths
        widths = receipt("widths.json")
        sections.append(("Width sweep and projection checks", render_widths(widths)))

    if (directory / "row-store/session.json").exists():
        if __package__:
            from .session_summary import render as render_session
        else:
            from session_summary import render as render_session
        require(latency is not None, "missing fresh writer control")
        session = receipt("row-store/session.json")
        if ci:
            require(session["profile"] == "sample", "expected the 128-frame session sample")
        sections.append(("Persistent writer and group sizes", render_session(session, latency)))
        warm = session["groups"][0]["warmed_ack_ns"]
        lines.append(f"| Warm Row write | {warm['p50_ns']/1e6:.3f} ms | "
                     f"Median durable acknowledgement for one frame across {warm['count']} requests |")

    if (directory / "appends.json").exists():
        if __package__:
            from .append_summary import render_appends
        else:
            from append_summary import render_appends
        sections.append(("Append costs and padding", render_appends(receipt("appends.json"))))

    for label, path in (("Column", "loader/recovery.txt"), ("Row", "row-store/recovery.txt")):
        trace = directory / path
        if trace.exists():
            sections.append((f"{label} recovery", render_recovery(label, trace.read_text())))

    lines.extend(["", "Oracle results matched. The one-page allocation succeeded and the control "
                  "with one byte less failed as expected.", "", "### Measurements and validation"])
    for label, content in sections:
        lines.extend(["", "<details>", f"<summary>{label}</summary>", "", content.strip(), "", "</details>"])
    if (directory / "resident.json").exists():
        if __package__:
            from .resident import render as render_resident
        else:
            from resident import render as render_resident
        resident = receipt("resident.json")
        require(resident["profile"] == profile, "resident and scan profiles differ")
        lines.extend(["", render_resident(resident, require_hashes=ci)])
    return "\n".join(lines) + "\n"


# This scheduled workflow checks out dev but still invokes this CLI with the
# pre-split scorecard. Select by immutable workflow identity, never missing
# files. Current proof replay always calls render_directory(ci=True) directly.
LEGACY_SCHEDULE = {
    "GITHUB_REPOSITORY": "CristianNichifor/crankbase",
    "GITHUB_EVENT_NAME": "schedule",
    "GITHUB_WORKFLOW_REF": "CristianNichifor/crankbase/.github/workflows/column.yml@refs/heads/main",
    "GITHUB_WORKFLOW_SHA": "2cd4c3b953d68c20e440028f3d9d8910dd5ecc7a",
    "PROFILE": "chunk",
}


# Other uploads from this workflow are checked for presence only. Their
# generating steps own their validation. Do not treat them as sealed proof.
LEGACY_ATTACHMENTS = """query/stages.csv row-store/schedule.json vector/host.txt
vector/disassembly.txt vector/samples.csv rle/sizes.json rle/decode.csv dictionary/sizes.json
bitpack/sizes.json codecs.csv tail/lengths.json tail/conversions.csv""".split()


def cli_report(directory, ci, env):
    # Discovery runs archived CLI replays with the same workflow environment.
    # Only the final summary step passes the runner's output root itself.
    if (not ci or not all(env.get(key) == value for key, value in LEGACY_SCHEDULE.items())
            or not directory.is_absolute() or str(directory) != env.get("RUNNER_TEMP")):
        return render_directory(directory, ci)

    if __package__:
        from .append_summary import render_appends
        from .check_summary import TRACES, fault_count
    else:
        from append_summary import render_appends
        from check_summary import TRACES, fault_count

    engine, compiler = env["ENGINE_REV"], env["COMPILER_REV"]
    profiles = {"row-store/latency.json": "sample", "mvp.json": "chunk", "appends.json": "smoke"}
    traces = {"loader/recovery.txt": "append", "row-store/recovery.txt": "row_recovery"}
    for name in ("evidence.json", *profiles, *traces, *LEGACY_ATTACHMENTS):
        path = directory / name
        require(path.is_file() and not path.is_symlink() and path.stat().st_size, f"missing or invalid {name}")
    current_only = set(CHUNK_FILES).difference(profiles) | {"resident.json", "service.json", "proof.json"}
    require(not any((directory / name).exists() for name in current_only), "mixed scheduled receipt sets")

    scan = load_json(directory / "evidence.json")
    require(scan["profile"] == "chunk", "expected scheduled chunk scan")
    validate_current(scan, engine, compiler, "4c2ab07d8df92d5a29aba873db8167ba6960bb0c")
    receipts = {name: load_json(directory / name) for name in profiles}
    for name, data in receipts.items():
        require(data["profile"] == profiles[name] and data["engine"] == dict(commit=engine, dirty=False)
                and data["compiler"] == dict(commit=compiler, dirty=False), f"unexpected scheduled {name}")
    validate_latency(receipts["row-store/latency.json"])
    render_snapshot(receipts["mvp.json"], scan)
    render_appends(receipts["appends.json"])
    counts = [fault_count(directory / name, TRACES[step][name]) for name, step in traces.items()]
    return ("## Partial compatibility · legacy scheduled workflow\n\n"
            f"CrankBase `{engine[:12]}` · Crank `{compiler[:12]}`\n\n"
            "Checked the generated scan and peers, Row sample, Column snapshot and append retries. "
            f"Recovery traces cover {counts[0]} Column and {counts[1]} Row fault cases. "
            "Checked presence only for the 12 additional attachments.\n\n"
            "This workflow omits persistent sessions, indexed ingestion, width sweeps, writer comparisons, "
            "resident and Hybrid service trials. It produces no sealed dev proof.\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="directory containing evidence.json")
    parser.add_argument("--ci", action="store_true", help="require all current profile receipts")
    args = parser.parse_args()
    try:
        print(cli_report(args.directory, args.ci, os.environ), end="")
    except (ValueError, KeyError, TypeError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
