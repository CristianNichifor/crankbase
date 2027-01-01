# SPDX-License-Identifier: Apache-2.0
"""Collect, independently replay and render the integer scan benchmark receipt."""

import argparse
from bisect import bisect_left, bisect_right
import csv
from functools import lru_cache
from hashlib import sha256
import io
import json
import os
import platform
import re
from statistics import median
import subprocess
from pathlib import Path
import struct

MASK = (1 << 64) - 1
PRIME = 1099511628211
ROWS = 256
TRIALS = 7
ITERATIONS = 8192
MODES = ("plain", "density", "delta")
DATASET_NAMES = ("constant", "timestamp", "clustered", "counter")
CSV_HEADER = ("dataset", "mode", "encoded_words", "trial", "iterations", "ns",
              "total_matches", "digest")
RECEIPT_KEYS = {"profile", "schema", "engine", "compiler", "run_id", "attempt", "platform",
                "binary_sha256", "scanner_sha256", "csv_sha256", "rows", "trials", "iterations", "cases"}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest_file(path):
    return sha256(Path(path).read_bytes()).hexdigest()


def datasets():
    return {
        "constant": [7] * ROWS,
        "timestamp": [1700000000000 + row * 1000 for row in range(ROWS)],
        "clustered": [row // 32 for row in range(ROWS)],
        "counter": [row * row + row for row in range(ROWS)],
    }


def density_words(values):
    low, high = min(values), max(values)
    runs = 1 + sum(value != values[i - 1] for i, value in enumerate(values[1:], 1))
    if high == 0:
        return 2
    if runs == 1 and len(values) > 1:
        return 3
    best_payload = len(values)
    if runs * 2 < best_payload:
        best_payload = runs * 2
    width = high.bit_length()
    packed = (len(values) * width + 63) // 64
    if packed < best_payload:
        best_payload = packed
    if low != 0 and high > low:
        frame_width = (high - low).bit_length()
        framed = 1 + (len(values) * frame_width + 63) // 64
        if framed < best_payload:
            best_payload = framed
    return best_payload + 2


def delta_words(values):
    deltas = [values[i] - values[i - 1] for i in range(1, len(values))]
    width = max((value.bit_length() for value in deltas), default=0)
    return 3 + (len(deltas) * width + 63) // 64


def encoded_word_counts():
    result = {}
    for name, values in datasets().items():
        result[name] = {"plain": ROWS, "density": density_words(values), "delta": delta_words(values)}
    return result


def fnv_word(state, word):
    for _ in range(8):
        state = ((state ^ (word & 255)) * PRIME) & MASK
        word >>= 8
    return state


@lru_cache(maxsize=4)
def value_index(dataset_name):
    values = datasets()[dataset_name]
    by_value = {}
    for row, value in enumerate(values):
        by_value[value] = by_value.get(value, 0) | (1 << row)
    ordered = sorted(by_value)
    prefix = [0]
    for value in ordered:
        prefix.append(prefix[-1] | by_value[value])
    return tuple(values), tuple(ordered), tuple(prefix)


def query_result(values, dataset_id, trial, iteration):
    a = (iteration * 37 + trial * 19 + dataset_id * 11) % ROWS
    b = (iteration * 91 + trial * 7 + dataset_id * 23) % ROWS
    left, right = values[a], values[b]
    lower, upper = min(left, right), max(left, right)
    if (iteration + trial + dataset_id) % 8 == 7:
        lower, upper = MASK, 0
    _, ordered, prefix = value_index(DATASET_NAMES[dataset_id])
    if lower <= upper:
        first, end = bisect_left(ordered, lower), bisect_right(ordered, upper)
        bits = prefix[end] ^ prefix[first]
    else:
        bits = 0
    count = bits.bit_count()
    words = [(bits >> (64 * limb)) & MASK for limb in range(4)]
    return count, words


def expected_stats(dataset_id, trial):
    values = tuple(datasets()[DATASET_NAMES[dataset_id]])
    total = 0
    digest = 14695981039346656037
    for iteration in range(ITERATIONS):
        count, words = query_result(values, dataset_id, trial, iteration)
        total += count
        digest = fnv_word(digest, count)
        for word in words:
            digest = fnv_word(digest, word)
    return total, f"{digest:016x}"


@lru_cache(maxsize=1)
def expected_cases():
    counts = encoded_word_counts()
    records = []
    for dataset_id, dataset in enumerate(DATASET_NAMES):
        for trial in range(TRIALS):
            total, digest = expected_stats(dataset_id, trial)
            for position in range(len(MODES)):
                mode = MODES[(trial + position) % len(MODES)]
                records.append({"dataset": dataset, "mode": mode,
                                "encoded_words": counts[dataset][mode], "trial": trial,
                                "iterations": ITERATIONS, "total_matches": total,
                                "digest": digest})
    return records


def parse_csv(raw):
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError as error:
        raise ValueError("scanner output is not ASCII") from error
    reader = csv.reader(io.StringIO(text, newline=""))
    try:
        header = next(reader)
    except StopIteration as error:
        raise ValueError("scanner CSV is empty") from error
    require(tuple(header) == CSV_HEADER, "scanner CSV header differs")
    require(text.endswith("\n") and "\r" not in text, "scanner CSV must use complete LF lines")
    rows = []
    for fields in reader:
        require(len(fields) == len(CSV_HEADER), "scanner CSV row has the wrong number of fields")
        dataset, mode, encoded, trial, iterations, ns, total, digest = fields
        try:
            integer_fields = {"encoded_words": encoded, "trial": trial, "iterations": iterations,
                              "ns": ns, "total_matches": total}
            parsed = {key: int(value) for key, value in integer_fields.items()}
        except ValueError as error:
            raise ValueError("scanner CSV contains a non-integer field") from error
        require(all(str(parsed[key]) == token for key, token in integer_fields.items()),
                "scanner CSV contains a noncanonical integer")
        record = {"dataset": dataset, "mode": mode, **parsed, "digest": digest}
        rows.append(record)
    return rows


def serialize_csv(cases):
    lines = [",".join(CSV_HEADER)]
    for case in cases:
        lines.append(",".join(str(case[field]) for field in CSV_HEADER))
    return ("\n".join(lines) + "\n").encode("ascii")


def validate_identity(value, name):
    require(type(value) is str and re.fullmatch(r"[0-9a-f]{40}", value) is not None,
            f"invalid {name} sha")


def verify(receipt, engine, compiler):
    require(type(receipt) is dict and set(receipt) == RECEIPT_KEYS, "receipt fields differ")
    require(receipt["profile"] == "integer-scan" and type(receipt["schema"]) is int and receipt["schema"] == 1,
            "wrong receipt profile")
    for field, expected in (("engine", engine), ("compiler", compiler)):
        validate_identity(expected, field)
        require(receipt[field] == expected, f"wrong {field} identity")
    for field, env_name in (("run_id", "GITHUB_RUN_ID"), ("attempt", "GITHUB_RUN_ATTEMPT")):
        value = receipt[field]
        require(value is None or type(value) is str, f"invalid {field}")
        if os.getenv(env_name):
            require(value == os.environ[env_name], f"wrong {field} identity")
    require(type(receipt["platform"]) is str and receipt["platform"], "missing platform")
    for field in ("binary_sha256", "scanner_sha256", "csv_sha256"):
        require(type(receipt[field]) is str and re.fullmatch(r"[0-9a-f]{64}", receipt[field]) is not None,
                f"invalid {field}")
    require(receipt["rows"] == ROWS and type(receipt["rows"]) is int, "wrong row count")
    require(receipt["trials"] == TRIALS and type(receipt["trials"]) is int, "wrong trial count")
    require(receipt["iterations"] == ITERATIONS and type(receipt["iterations"]) is int,
            "wrong iteration count")
    cases = receipt["cases"]
    expected_records = expected_cases()
    require(type(cases) is list and len(cases) == len(expected_records), "incomplete scanner cases")
    for index, (case, expected) in enumerate(zip(cases, expected_records, strict=True)):
        require(type(case) is dict and set(case) == set(expected) | {"ns"}, "scanner case fields differ")
        for key, value in expected.items():
            require(case[key] == value and type(case[key]) is type(value),
                    f"wrong {key} in scanner case {index}")
        require(type(case["ns"]) is int and 0 < case["ns"] < 2**64,
                f"invalid time in scanner case {index}")
    require(sha256(serialize_csv(cases)).hexdigest() == receipt["csv_sha256"],
            "CSV hash does not match canonical replay")
    return receipt


def collect(directory, engine, compiler):
    directory = Path(directory)
    binary = directory / "integer_scan"
    result = subprocess.run([binary, "--bench"], capture_output=True, timeout=180)
    require(result.returncode == 0, f"integer scanner failed ({result.returncode}): {result.stderr[:240]!r}")
    records = parse_csv(result.stdout)
    expected = expected_cases()
    require(len(records) == len(expected), "wrong number of scanner CSV records")
    for index, (record, model) in enumerate(zip(records, expected, strict=True)):
        require({key: record[key] for key in model} == model, f"scanner CSV differs from oracle at row {index}")
    receipt = {"profile": "integer-scan", "schema": 1, "engine": engine, "compiler": compiler,
               "run_id": os.getenv("GITHUB_RUN_ID"), "attempt": os.getenv("GITHUB_RUN_ATTEMPT"),
               "platform": platform.platform(), "binary_sha256": digest_file(binary),
               "scanner_sha256": digest_file(directory / "scanner" / "module.so"),
               "csv_sha256": sha256(result.stdout).hexdigest(), "rows": ROWS,
               "trials": TRIALS, "iterations": ITERATIONS, "cases": records}
    verify(receipt, engine, compiler)
    return receipt


def render(receipt, engine, compiler):
    verify(receipt, engine, compiler)
    words = encoded_word_counts()
    lines = ["## Integer range scan · synthetic distributions", "",
             f"CrankBase `{engine[:12]}` · Crank `{compiler[:12]}` · {receipt['platform']}", "",
             "| Dataset | Mode | Words / block | Median ns / block |", "| --- | --- | ---: | ---: |"]
    for dataset in DATASET_NAMES:
        for mode in MODES:
            samples = [case["ns"] for case in receipt["cases"]
                       if case["dataset"] == dataset and case["mode"] == mode]
            lines.append(f"| {dataset} | {mode} | {words[dataset][mode]:,} | {median(samples) / ITERATIONS:.2f} |")
    totals = {mode: sum(words[name][mode] for name in DATASET_NAMES) for mode in MODES}
    lines += ["", "### Encoded word totals", "",
              "| Mode | Four dataset blocks | Plain words | Reduction |",
              "| --- | ---: | ---: | ---: |"]
    raw_words = ROWS * len(DATASET_NAMES)
    for mode in MODES:
        total = totals[mode]
        lines.append(f"| {mode} | {total:,} | {raw_words:,} | {raw_words / total:.2f}× |")
    lines += ["", f"{TRIALS} trials × {ITERATIONS:,} scans per dataset and mode across 4 deterministic datasets, "
              f"{ROWS} u64 values each. Encoded-word totals count one block per dataset, not repeated "
              "trials. Median is elapsed scan time divided by scan count.",
              "", "The timed interval includes the C ABI call, scan and result writes. Dataset and codec "
              "construction, query generation, correctness verification, digest calculation and CSV "
              "formatting are outside that interval. This is a synthetic in-process microbenchmark. "
              "It does not measure storage, network, SQL or end-to-end latency.", "",
              f"Crank module SHA-256 `{receipt['scanner_sha256']}` · Driver SHA-256 `{receipt['binary_sha256']}` · CSV SHA-256 `{receipt['csv_sha256']}`"]
    if receipt["run_id"] is not None or receipt["attempt"] is not None:
        lines.append(f"GitHub run `{receipt['run_id']}` attempt `{receipt['attempt']}`")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", required=True)
    parser.add_argument("--compiler", required=True)
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument("--collect", type=Path)
    args = parser.parse_args(argv)
    if args.collect is not None:
        data = collect(args.collect, args.engine, args.compiler)
        args.receipt.write_text(json.dumps(data, indent=2) + "\n")
    else:
        data = json.loads(args.receipt.read_text())
    print(render(data, args.engine, args.compiler))
    print(f"\nReceipt SHA-256 `{digest_file(args.receipt)}`")


if __name__ == "__main__":
    main()
