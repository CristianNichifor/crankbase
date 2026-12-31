# SPDX-License-Identifier: Apache-2.0
"""Linux CLI comparison of fresh-process reads of persisted wide tables."""

import argparse
import hashlib
import itertools
import json
import math
import os
from pathlib import Path
import statistics
import struct
import subprocess
import sys
import tempfile

from mvp import FULL, PROFILES, ROOT, build, host, measure, projected, revision
from oracle import COLUMNS, expected
from projection_reads import index_and_check, validate_reads
from trials import orders

ENGINES = ("CrankBase", "DuckDB", "ClickHouse")
SELECTIVE = "CrankBase selective"
LAST = COLUMNS - 1


def addition(terms):
    # Balance the expression tree to keep SQL nesting logarithmic.
    while len(terms) > 1:
        terms = [f"({a}+{b})" for a, b in zip(terms[::2], terms[1::2])] + (
            terms[-1:] if len(terms) % 2 else [])
    return terms[0]


def queries(engine, rows):
    duck = engine == "DuckDB"
    table = "wide" if duck else "default.wide"
    source = f"range({rows}) t(i)" if duck else f"numbers({rows})"
    index = "i" if duck else "number"
    storage = "" if duck else " ENGINE=MergeTree ORDER BY tuple()"
    columns = [f"c{col}" for col in range(COLUMNS)]
    definitions = []
    for col, field in enumerate(columns):
        value = f"(({index}*17+{col * 31 + 7})%1024)"
        cast = f"CAST({value} AS UBIGINT)" if duck else f"toUInt64({value})"
        definitions.append(f"{cast} AS {field}")
    create = f"CREATE TABLE {table}{storage} AS SELECT {','.join(definitions)} FROM {source}"
    weighted = addition([f"{field}*{col+1}" for col, field in enumerate(columns)])
    checksum = (f"SELECT count(*),sum(CASE WHEN c0<256 THEN 1 ELSE 0 END),sum({addition(columns)}),"
                f"sum(CASE WHEN c0<256 THEN {weighted} ELSE 0 END) FROM {table}")
    projection = f"SELECT count(*),sum(c{LAST}) FROM {table} WHERE c0<256"
    return {"create": create, "checksum": checksum, "projection": projection}


def sql_command(engine, executable, sql, create):
    if engine == "DuckDB":
        return [executable, "store.duckdb", "-csv", "-noheader", *([] if create else ["-readonly"]),
                "-c", "SET threads=1; " + sql]
    return [executable, "local", "--path", "store", "--max_threads", "1",
            "--max_block_size", "8192", "--max_query_size", "1048576",
            "--query", sql if create else sql + " FORMAT CSV"]


def sql_answer(answer, operation):
    fields = answer.splitlines()
    indices = (0, 4, 5, 6) if operation == "checksum" else (1, 2)
    return b",".join(fields[i] for i in indices) + b"\n"


def benchmark(args, work):
    first = PROFILES[args.profile]
    rows = first + 1
    core = min(os.sched_getaffinity(0))
    prefix = ["taskset", "-c", str(core)]
    rss = work / "rss"
    log = []
    data = {"engine": revision(ROOT), "compiler": revision(args.compiler), "host": host(work),
            "cpu_affinity": core, "profile": args.profile, "rows": rows, "columns": COLUMNS,
            "formula": "(17*r+31*c+7)%1024", "logical_bytes": rows * COLUMNS * 8,
            "scope": "fresh CLI processes, persisted tables, OS cache uncontrolled after warmup",
            "builds": {name: build(args.compiler, work, name, limit)
                       for name, limit in (("reader", "4MiB"), ("loader", "8MiB"),
                                           ("indexer", "4MiB"), ("selective", "4MiB"))},
            "sql": {}, "samples": log}
    folders = {name: work / name for name in ENGINES}
    for path in folders.values():
        path.mkdir()
    subprocess.run([sys.executable, ROOT / "benchmarks/mvp.py", "--generate", "--profile", args.profile],
                   cwd=work, check=True)
    for batch in (1, 2):
        with (work / f"batch-{batch}").open("rb") as stream:
            measure(log, f"load-{batch}", prefix + [work / "loader/program"], folders["CrankBase"],
                    rss, f"{batch}\n".encode(), stdin=stream)
    tools = {"DuckDB": args.duckdb, "ClickHouse": args.clickhouse}
    for name, tool in tools.items():
        version = [tool, "--version"] if name == "DuckDB" else [tool, "local", "--version"]
        with tool.open("rb") as stream:
            sha = hashlib.file_digest(stream, "sha256").hexdigest()
        data["builds"][name] = {"version": subprocess.check_output(version, text=True).strip(),
                                "sha256": sha, "bytes": tool.stat().st_size}
        data["sql"][name] = queries(name, rows)
        create = sql_command(name, tool, data["sql"][name]["create"], True)
        measure(log, f"load-{name}", prefix + create, folders[name], rss, b"")
    data["file_bytes_after_load"] = {
        name: sum(f.stat().st_size for f in folder.rglob("*") if f.is_file() and not f.is_symlink())
        for name, folder in folders.items()}
    data["projection_io"] = index_and_check(work, folders["CrankBase"], prefix, rows, log)
    folders[SELECTIVE] = folders["CrankBase"]
    data["cli_options"] = {"DuckDB": "-readonly -csv -noheader with SET threads=1",
                           "ClickHouse": "local --max_threads 1 --max_block_size 8192 --max_query_size 1048576",
                           "CrankBase": "reader, 4MiB heap, little-endian u16 projection"}
    for op, col, answer in (("checksum", FULL, expected(rows)), ("projection", LAST, projected(rows, LAST))):
        variants = ENGINES if op == "checksum" else (*ENGINES, SELECTIVE)
        schedule = itertools.permutations(variants) if op == "checksum" else orders(variants)
        for index, order in enumerate([variants, *schedule]):
            for name in order:
                if name in ("CrankBase", SELECTIVE):
                    command = [work / ("reader/program" if name == "CrankBase" else "selective/program")]
                    stdin, expected_bytes = struct.pack("<H", col), answer
                else:
                    command = sql_command(name, tools[name], data["sql"][name][op], False)
                    stdin, expected_bytes = b"", sql_answer(answer, op)
                measure(log, op, prefix + command, folders[name], rss, expected_bytes, input=stdin)
                log[-1].update(engine=name, round=index)
    return data


def validate(data):
    rows = PROFILES[data["profile"]] + 1
    if (data["rows"], data["columns"], data["logical_bytes"]) != (rows, COLUMNS, rows * COLUMNS * 8):
        raise ValueError("inconsistent table dimensions")
    indexed = "projection_io" in data
    if indexed:
        validate_reads(rows, data["projection_io"], data["samples"])
    for op, answer in (("checksum", expected(rows)), ("projection", projected(rows, LAST))):
        extra = indexed and op == "projection"
        variants = (*ENGINES, SELECTIVE) if extra else ENGINES
        schedule = orders(variants) if extra else itertools.permutations(variants)
        sequence = [(i, name) for i, order in enumerate([variants, *schedule]) for name in order]
        samples = [s for s in data["samples"] if s["stage"] == op]
        if [(s["round"], s["engine"]) for s in samples] != sequence:
            raise ValueError(f"incomplete or reordered {op} comparison")
        for sample in samples:
            result = answer if sample["engine"] in ("CrankBase", SELECTIVE) else sql_answer(answer, op)
            if sample["stdout"].encode() != result:
                raise ValueError(f"{op} result differs from oracle")
            if any(type(sample[k]) is not int or sample[k] <= 0 for k in ("elapsed_ns", "peak_rss_kib")):
                raise ValueError("invalid time or peak RSS")


def render(data):
    validate(data)
    io = data.get("projection_io")
    rounds = "six checksum and eight projection rounds" if io else "six rounds"
    lines = ["## Persisted reads · one logical CPU", "",
             f"CrankBase `{data['engine']['commit'][:12]}` · DuckDB {data['builds']['DuckDB']['version']} · "
             f"{data['builds']['ClickHouse']['version']}", "",
             f"{data['rows']:,} rows × {COLUMNS:,} unsigned 64-bit columns. "
             f"Fresh processes, {rounds} after one warm-up per query. "
             "Includes startup, SQL planning where applicable, verification and exit. "
             "Footprints and verification work differ by engine. OS cache state is uncontrolled.", "",
             "| Query | Engine | Median ms | Median RSS KiB | Logical GB/s |",
             "| --- | --- | ---: | ---: | ---: |"]
    medians = {}
    for query in ("checksum", "projection"):
        extra = io and query == "projection"
        for engine in ((*ENGINES, SELECTIVE) if extra else ENGINES):
            samples = [s for s in data["samples"] if s["stage"] == query and s["engine"] == engine and s["round"]]
            ns = statistics.median(s["elapsed_ns"] for s in samples)
            medians[query, engine] = ns
            rss = statistics.median(s["peak_rss_kib"] for s in samples)
            rate = f"{data['logical_bytes']/ns:.3f}" if query == "checksum" else "—"
            lines.append(f"| {query} | {engine} | {ns/1e6:.3f} | {rss:,.0f} | {rate} |")
    lines.extend(["", "Checksum reads all 1,500 columns. Projection counts qualifying rows and sums "
                  "the last column where the first is below 256. All outputs match the row oracle. "
                  "These CLI results include setup and do not predict steady-state server throughput.", "",
                  "File sizes after loading include per-engine metadata. "
                  + " · ".join(f"{name} {data['file_bytes_after_load'][name]:,} B" for name in ENGINES)])
    if io:
        strict, selected = io["reader"], io["selective"]
        saved = medians["projection", "CrankBase"] - medians["projection", SELECTIVE]
        if saved > 0:
            reads = math.ceil(io["index_ns"] / saved)
            crossover = (f"Estimated queries to recover the build cost on an unchanged snapshot "
                         f"at these medians = {reads:,}.")
        else:
            crossover = "At these medians the build cost cannot be recovered by repeating this query."
        lines.extend(["", "### CrankBase projection verification", "",
                      f"Strict verification read {strict['bytes']:,} bytes in {strict['calls']:,} calls. "
                      f"Selective verification read {selected['bytes']:,} bytes in {selected['calls']:,} calls. "
                      "Counts cover regular-file reads in separate instrumented processes, including metadata. "
                      "The selective path verifies only the key and requested column.", "",
                      f"Index preparation took {io['index_ns']/1e6:.3f} ms and added {io['index_bytes']:,} bytes. "
                      "Query latency excludes this build. " + crossover])
    return "\n".join(lines)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("compiler", "duckdb", "clickhouse", "receipt"):
        parser.add_argument("--" + name, type=lambda s: Path(s).resolve(), required=True)
    parser.add_argument("--profile", choices=PROFILES, default="smoke")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as temp:
        result = benchmark(args, Path(temp))
    report = render(result)
    args.receipt.write_text(json.dumps(result, indent=2) + "\n")
    print(report)
