# SPDX-License-Identifier: Apache-2.0
"""Collect, validate and compare matched integer scanner runs in ABBA order."""

import argparse
from hashlib import sha256
import json
import os
import platform
from statistics import median
from pathlib import Path
import re

if __package__:
    from . import integer_receipt
else:
    import integer_receipt

ORDER = ("baseline", "head", "head", "baseline")
PAIR_KEYS = {"profile", "schema", "engine", "baseline", "compiler", "run_id", "attempt",
             "host", "platform", "binaries", "order", "runs"}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def valid_sha(value, label):
    require(type(value) is str and re.fullmatch(r"[0-9a-f]{40}", value) is not None,
            f"invalid {label} sha")


def verify(receipt, engine, baseline, compiler):
    require(type(receipt) is dict and set(receipt) == PAIR_KEYS, "pair receipt fields differ")
    require(receipt["profile"] == "integer-scan-pair" and type(receipt["schema"]) is int and receipt["schema"] == 1,
            "wrong pair receipt profile")
    for field, sha in (("engine", engine), ("baseline", baseline), ("compiler", compiler)):
        valid_sha(sha, field)
        require(receipt[field] == sha, f"wrong {field} identity")
    require(engine != baseline, "baseline and head engines are identical")
    for field, env_name in (("run_id", "GITHUB_RUN_ID"), ("attempt", "GITHUB_RUN_ATTEMPT")):
        value = receipt[field]
        require(value is None or type(value) is str, f"invalid pair {field}")
        if os.getenv(env_name):
            require(value == os.environ[env_name], f"wrong pair {field}")
    require(type(receipt["host"]) is str and receipt["host"], "missing pair host")
    require(type(receipt["platform"]) is str and receipt["platform"], "missing pair platform")
    binaries = receipt["binaries"]
    require(type(binaries) is dict and set(binaries) == {"baseline", "head"}, "pair binaries differ")
    for role, digest in binaries.items():
        require(type(digest) is str and re.fullmatch(r"[0-9a-f]{64}", digest) is not None,
                f"invalid {role} binary sha256")
    require(receipt["order"] == list(ORDER), "pair order is not balanced ABBA")
    runs = receipt["runs"]
    require(type(runs) is list and len(runs) == len(ORDER), "incomplete paired runs")
    scanners = {}
    seen_binaries = {"baseline": [], "head": []}
    for index, (run, role) in enumerate(zip(runs, ORDER, strict=True)):
        require(type(run) is dict and set(run) == {"role", "host", "receipt"},
                f"malformed run wrapper {index}")
        require(run["role"] == role, f"wrong build at ABBA position {index}")
        require(run["host"] == receipt["host"], "paired scans were collected on different hosts")
        engine_sha = baseline if role == "baseline" else engine
        child = integer_receipt.verify(run["receipt"], engine_sha, compiler)
        require(child["run_id"] == receipt["run_id"] and child["attempt"] == receipt["attempt"],
                "paired scans have different GitHub run identity")
        require(child["platform"] == receipt["platform"], "paired scans have different platform identity")
        require(scanners.setdefault(role, child["scanner_sha256"]) == child["scanner_sha256"],
                f"{role} scanner changed between paired runs")
        seen_binaries[role].append(child["binary_sha256"])
    for role in ("baseline", "head"):
        require(len(set(seen_binaries[role])) == 1, f"{role} binary changed between paired runs")
        require(seen_binaries[role][0] == binaries[role], f"wrong {role} binary hash")
    require(binaries["baseline"] != binaries["head"], "paired binary hashes are identical")
    return receipt


def collect(directory, engine, baseline, compiler):
    directory = Path(directory)
    integer_receipt.expected_cases()  # Prepare the independent oracle before the first run.
    programs = {"head": directory / "integer_scan",
                "baseline": directory / "baseline" / "integer_scan"}
    runs = []
    for role in ORDER:
        binary = programs[role]
        child = integer_receipt.collect(binary.parent, baseline if role == "baseline" else engine, compiler)
        runs.append({"role": role, "host": platform.node(), "receipt": child})
    binaries = {
        "baseline": runs[0]["receipt"]["binary_sha256"],
        "head": runs[1]["receipt"]["binary_sha256"],
    }
    receipt = {"profile": "integer-scan-pair", "schema": 1,
               "engine": engine, "baseline": baseline, "compiler": compiler,
               "run_id": os.getenv("GITHUB_RUN_ID"), "attempt": os.getenv("GITHUB_RUN_ATTEMPT"),
               "host": platform.node(), "platform": platform.platform(), "binaries": binaries,
               "order": list(ORDER), "runs": runs}
    verify(receipt, engine, baseline, compiler)
    return receipt


def sample_medians(receipt):
    result = {}
    for dataset in integer_receipt.DATASET_NAMES:
        for mode in integer_receipt.MODES:
            samples = {"baseline": [], "head": []}
            for run in receipt["runs"]:
                for case in run["receipt"]["cases"]:
                    if case["dataset"] == dataset and case["mode"] == mode:
                        samples[run["role"]].append(case["ns"])
            require(all(len(samples[role]) == 14 for role in samples),
                    f"expected 14 timing samples for {dataset}/{mode}")
            result[dataset, mode] = {role: median(values) / integer_receipt.ITERATIONS
                                     for role, values in samples.items()}
    return result


def render(receipt, engine, baseline, compiler):
    verify(receipt, engine, baseline, compiler)
    medians = sample_medians(receipt)
    lines = ["## Matched integer range scan comparison", "",
             f"Baseline `{baseline[:12]}` · head `{engine[:12]}` · compiler `{compiler[:12]}`",
             f"Host `{receipt['host']}` · {receipt['platform']}", "",
             "| Dataset | Mode | Baseline median ns/block | Head median ns/block | Head change |",
             "| --- | --- | ---: | ---: | ---: |"]
    for dataset in integer_receipt.DATASET_NAMES:
        for mode in integer_receipt.MODES:
            base = medians[dataset, mode]["baseline"]
            head = medians[dataset, mode]["head"]
            change = (head / base - 1) * 100 if base else 0
            lines.append(f"| {dataset} | {mode} | {base:.2f} | {head:.2f} | {change:+.1f}% |")
    lines += ["", "Each build contributes 14 samples per dataset/mode from seven trials in each of its two "
              "fresh-process runs. Collection order was baseline, head, head, baseline (ABBA). "
              "Both builds used the same compiler, host, platform, run and attempt.", "",
              "The timed interval includes the C ABI call, scan and result writes. Dataset/codec "
              "construction, query generation, correctness verification, digest calculation and CSV "
              "formatting are outside the timed interval. These are synthetic in-process microbenchmarks. "
              "They exclude storage, network, SQL or end-to-end latency.", "",
              f"Baseline binary SHA-256 `{receipt['binaries']['baseline']}` · head binary SHA-256 "
              f"`{receipt['binaries']['head']}`"]
    if receipt["run_id"] is not None or receipt["attempt"] is not None:
        lines.append(f"GitHub run `{receipt['run_id']}` attempt `{receipt['attempt']}`")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", required=True)
    parser.add_argument("--baseline", required=True)
    parser.add_argument("--compiler", required=True)
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument("--collect", type=Path)
    args = parser.parse_args(argv)
    if args.collect is not None:
        data = collect(args.collect, args.engine, args.baseline, args.compiler)
        args.receipt.write_text(json.dumps(data, indent=2) + "\n")
    else:
        data = json.loads(args.receipt.read_text())
    print(render(data, args.engine, args.baseline, args.compiler))
    print(f"\nReceipt SHA-256 `{sha256(args.receipt.read_bytes()).hexdigest()}`")


if __name__ == "__main__":
    main()
