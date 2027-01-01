# SPDX-License-Identifier: Apache-2.0
"""Linux collection and replay for the bounded synthetic business profile."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from statistics import median
import subprocess
from tempfile import TemporaryDirectory

import business_oracle as oracle
from realistic_sparse import unique_object

ORDERS = (1, 2, 2, 1)
LIMIT = 1048576
PROFILE = "realistic-business"


def metrics(data, trials):
    # Compare complete logical values with independently addressable blocks.
    # This models a two-byte length, separate from the test transport.
    framed = data["encoded_bytes"] + 2 * data["blocks"]
    logical = data["logical_bytes"]
    ratio = logical / framed
    peak = max(t["peak_rss_kib"] for t in trials)
    plain = median(t["plain_ns"] for t in trials)
    decoded = median(t["decoded_ns"] for t in trials)
    return dict(framed_bytes=framed, compression_ratio=ratio, peak_rss_kib=peak,
                plain_median_ns=plain, decoded_median_ns=decoded,
                plain_logical_gb_s=logical/plain, decoded_logical_gb_s=logical/decoded,
                decoded_over_plain_speed=plain/decoded,
                meets_ratio_5x=ratio >= 5, meets_peak_2_5_mib=peak <= 2560,
                meets_scan_parity=decoded <= plain)


def collect(program, engine, compiler):
    with program.with_name("module.c").open() as source:
        if source.readline().strip() != f"#define UNI_MEMORY_LIMIT {LIMIT}ULL":
            raise ValueError("unverified native heap cap")
    trials = []
    with TemporaryDirectory() as work:
        rss = Path(work) / "rss"
        for order in ORDERS:
            raw = subprocess.check_output(["/usr/bin/time", "-f", "%M", "-o", rss, program],
                                          input=bytes([order]), timeout=180)
            t = oracle.verify_stream(raw, timed=True)
            trials.append(dict(t, order=order, peak_rss_kib=int(rss.read_text())))
    data = oracle.summary()
    return dict(schema=1, profile=PROFILE, engine=engine, compiler=compiler,
                run_id=os.getenv("GITHUB_RUN_ID"), attempt=os.getenv("GITHUB_RUN_ATTEMPT"),
                heap_limit_bytes=LIMIT, binary_sha256=sha256(program.read_bytes()).hexdigest(),
                data=data, trials=trials, metrics=metrics(data, trials))


def same(a, b):
    return json.dumps(a, sort_keys=True, allow_nan=False) == json.dumps(b, sort_keys=True, allow_nan=False)


def render(record, engine, compiler):
    if set(record) != {"schema", "profile", "engine", "compiler", "run_id", "attempt",
                       "heap_limit_bytes", "binary_sha256", "data", "trials", "metrics"}:
        raise ValueError("unexpected receipt structure")
    if (not same(record["schema"], 1) or record["profile"] != PROFILE or
            not same(record["heap_limit_bytes"], LIMIT) or
            not re.fullmatch("[0-9a-f]{64}", record["binary_sha256"])):
        raise ValueError("invalid business receipt")
    for key, value in (("engine", engine), ("compiler", compiler)):
        if not re.fullmatch("[0-9a-f]{40}", value) or record[key] != value:
            raise ValueError(f"wrong {key}")
    ids = record["run_id"], record["attempt"]
    if ids != (None, None) and not all(isinstance(v, str) and re.fullmatch("[1-9][0-9]*", v) for v in ids):
        raise ValueError("invalid run identity")
    for name, value in zip(("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"), ids):
        if name in os.environ and os.environ[name] != value:
            raise ValueError("wrong run identity")
    data = oracle.summary()
    if not same(data, record["data"]):
        raise ValueError("fixture does not match oracle")
    trials = record["trials"]
    for t, order in zip(trials, ORDERS, strict=True):
        if (set(t) != {"order", "blocks", "plain_ns", "decoded_ns", "query_sha256", "peak_rss_kib"}
                or not same(t["order"], order) or not same(t["blocks"], data["blocks"])
                or t["query_sha256"] != data["query_sha256"]
                or any(type(t[k]) is not int or t[k] <= 0 for k in ("plain_ns", "decoded_ns", "peak_rss_kib"))):
            raise ValueError("bad scan trial")
    m = metrics(data, trials)
    if not same(m, record["metrics"]):
        raise ValueError("inconsistent measurements")
    lines = ["## Synthetic business columns", "",
             f"1,024 rows × 1,500 columns · {data['nulls']:,} nulls · four 256-row pages", "",
             "| Codec | Blocks | Direct bytes | Encoded bytes | Saved bytes |",
             "|---|---:|---:|---:|---:|"]
    for name, item in sorted(data["codecs"].items()):
        lines.append(f"| {name} | {item['blocks']:,} | {item['raw_bytes']:,} | "
                     f"{item['encoded_bytes']:,} | {item['savings_bytes']:,} |")
    lines.extend(["", f"{data['logical_bytes']:,} logical value bytes / {m['framed_bytes']:,} bytes "
                  f"including two modeled length bytes per block = **{m['compression_ratio']:.3f}×**.",
                  "", "| Goal | Measured | Met |", "|---|---:|---|",
                  f"| At least 5× | {m['compression_ratio']:.3f}× | {m['meets_ratio_5x']} |",
                  f"| Peak RSS ≤ 2.5 MiB | {m['peak_rss_kib']/1024:.3f} MiB | {m['meets_peak_2_5_mib']} |",
                  f"| Decoded speed ≥ plain | {m['decoded_over_plain_speed']:.3f}× | {m['meets_scan_parity']} |",
                  "", "Median summed block times across four native processes under a 1 MiB heap cap.",
                  f"Plain checksum {m['plain_median_ns']/1e6:.3f} ms ({m['plain_logical_gb_s']:.3f} logical GB/s). "
                  f"Decode and checksum {m['decoded_median_ns']/1e6:.3f} ms "
                  f"({m['decoded_logical_gb_s']:.3f} logical GB/s).",
                  "", "Generation, encoding, transport and Python replay are outside scan timing. "
                  "These hot block scans do not measure storage or SQL performance.",
                  "", f"Oracle-verified scan digest `{data['query_sha256']}`"])
    return "\n".join(lines)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument("--engine", required=True)
    parser.add_argument("--compiler", required=True)
    args = parser.parse_args()
    raw = args.receipt.read_bytes()
    print(render(json.loads(raw, object_pairs_hook=unique_object), args.engine, args.compiler))
    print(f"\nReceipt SHA-256 `{sha256(raw).hexdigest()}`")
