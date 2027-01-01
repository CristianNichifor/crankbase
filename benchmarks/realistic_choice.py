# SPDX-License-Identifier: Apache-2.0
"""Collect or replay deterministic native per-block codec choices."""

import argparse
from collections import Counter
import copy
from functools import lru_cache
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import struct
import subprocess

import realistic_model as model
from realistic_sparse import cells, unique_object
from test_front_strings import encode as front
from test_sparse_dictionary import encode as dictionary
from test_xor_float import encode as xor


def float_body(bits, density):
    # The XOR encoder already includes a one-byte selector, even on raw
    # fallback. Keep its result on ties with the tagged density candidate.
    return min(xor(bits), b"\x02" + density, key=len)


@lru_cache(maxsize=1)
def _oracle():
    base = model.summary()
    stats = Counter(dict.fromkeys(("raw_blocks", "xor_blocks", "density_blocks",
                                   "direct_blocks", "dictionary_blocks", "front_blocks"), 0))
    stream = bytearray()
    baseline = sha256()
    for i, (raw, compact) in enumerate(zip(model.blocks(), model.blocks(compact=True), strict=True)):
        column = i % model.COLUMNS
        original = compact
        if column >= model.NUMERIC_COLUMNS:
            values = cells(raw)
            original = dictionary(values)
            candidate = front(values)
            block = min(original, candidate, key=len)
            kind = {0: "direct", 64: "front", 128: "dictionary"}[block[0] & 192]
            stats[kind + "_blocks"] += 1
            stats["sparse_bytes"] += len(original)
            stats["front_candidate_bytes"] += len(candidate)
            stats["string_bytes"] += len(block)
        elif column >= model.METADATA_COLUMNS and column % 2 == 0:
            bits = struct.unpack_from("<256Q", raw, 32)
            body = float_body(bits, compact[9:])
            block = struct.pack("<BQ", 0, len(body)) + body
            stats[("raw", "xor", "density")[body[0]] + "_blocks"] += 1
            stats["float_header_bytes"] += 9
            stats["selector_bytes"] += 1
            stats["raw_float_bytes"] += 8 * len(bits)
            stats["density_float_bytes"] += len(compact) - 9
            stats["chosen_float_bytes"] += len(body) - 1
        else:
            block = compact
            stats["integer_bytes"] += len(block)
        baseline.update(original)
        stream.extend(block)

    sparse = (stats["integer_bytes"] + stats["float_header_bytes"]
              + stats["density_float_bytes"] + stats["sparse_bytes"])
    chosen = (stats["integer_bytes"] + stats["float_header_bytes"] + stats["selector_bytes"]
              + stats["chosen_float_bytes"] + stats["string_bytes"])
    if chosen != len(stream):
        raise ValueError("stream byte accounting")
    result = {k: base[k] for k in ("seed", "pages", "rows", "rows_per_page", "columns",
                                  "counts", "logical_bytes", "compact_bytes", "compact_sha256")}
    result.update(stats)
    result.update(raw_sha256=base["sha256"], baseline_sha256=baseline.hexdigest(),
                  baseline_bytes=sparse, savings_bytes=sparse - chosen,
                  native_sha256=sha256(stream).hexdigest(), native_bytes=chosen)
    return bytes(stream), result


def summary():
    return copy.deepcopy(_oracle()[1])


def verify_stream(raw):
    if raw != _oracle()[0]:
        raise ValueError("native choice stream differs from the independent byte model")


def collect(program, engine, compiler):
    raw = subprocess.check_output([program], timeout=120)
    verify_stream(raw)
    return dict(schema=1, profile="realistic_choice", engine=engine, compiler=compiler,
                run_id=os.getenv("GITHUB_RUN_ID"), attempt=os.getenv("GITHUB_RUN_ATTEMPT"),
                binary_sha256=sha256(program.read_bytes()).hexdigest(), mixed=summary())


def render(record, engine, compiler):
    if not isinstance(record, dict) or set(record) != {
            "schema", "profile", "engine", "compiler", "run_id", "attempt", "binary_sha256", "mixed"}:
        raise ValueError("unexpected receipt structure")
    for field, sha in (("engine", engine), ("compiler", compiler)):
        if not re.fullmatch("[0-9a-f]{40}", sha) or record[field] != sha:
            raise ValueError(f"wrong {field}")
    if not isinstance(record["binary_sha256"], str) or not re.fullmatch("[0-9a-f]{64}", record["binary_sha256"]):
        raise ValueError("invalid binary digest")
    run = (record["run_id"], record["attempt"])
    if run != (None, None) and not all(isinstance(s, str) and re.fullmatch("[1-9][0-9]*", s) for s in run):
        raise ValueError("invalid run identity")
    for value, key in zip(run, ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT")):
        if key in os.environ and os.environ[key] != value:
            raise ValueError("wrong run identity")
    if type(record["schema"]) is not int or record["schema"] != 1 or record["profile"] != "realistic_choice":
        raise ValueError("wrong schema or profile")
    m = summary()
    if json.dumps(record["mixed"], sort_keys=True, allow_nan=False) != json.dumps(m, sort_keys=True):
        raise ValueError("receipt differs from oracle")
    logical, baseline, native = m["logical_bytes"], m["baseline_bytes"], m["native_bytes"]
    return f"""## Per-block codec choices on mixed columns

The native stream matches the byte model for {m['rows']:,} rows and {m['columns']:,} columns.

| Component | Density + sparse dictionary | Per-block choice |
|---|---:|---:|
| Integers including framing | {m['integer_bytes']:,} | {m['integer_bytes']:,} |
| Float null modes and lengths | {m['float_header_bytes']:,} | {m['float_header_bytes']:,} |
| Float selectors | 0 | {m['selector_bytes']:,} |
| Float bodies | {m['density_float_bytes']:,} | {m['chosen_float_bytes']:,} |
| Strings including framing | {m['sparse_bytes']:,} | {m['string_bytes']:,} |
| **Total bytes** | **{baseline:,}** | **{native:,}** |

| Block encoding | Blocks selected |
|---|---:|
| XOR | {m['xor_blocks']:,} |
| Density | {m['density_blocks']:,} |
| Raw float bits | {m['raw_blocks']:,} |
| Front coding | {m['front_blocks']:,} |
| Dictionary | {m['dictionary_blocks']:,} |
| Direct strings | {m['direct_blocks']:,} |

Raw float bodies alone cost {m['raw_float_bytes']:,} bytes. Float selection saved
{m['density_float_bytes']-m['chosen_float_bytes']-m['selector_bytes']:,} bytes over density
after one selector byte per float block, including raw fallback.
Front coding with direct fallback alone costs {m['front_candidate_bytes']:,} bytes.
Allowing it alongside dictionaries saved {m['sparse_bytes']-m['string_bytes']:,} bytes.
String selectors share the null-mode byte.

Net savings were **{m['savings_bytes']:,} bytes ({m['savings_bytes']/baseline:.2%})**.
Against {logical:,} logical bytes the ratio changed from {logical/baseline:.3f}× to {logical/native:.3f}×.
These are fixture stream sizes. No throughput or on-disk database size was measured.

Native stream SHA-256 `{m['native_sha256']}`"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--program", type=Path)
    parser.add_argument("--engine", required=True)
    parser.add_argument("--compiler", required=True)
    parser.add_argument("--receipt", type=Path, required=True)
    args = parser.parse_args()
    if args.program:
        record = collect(args.program.resolve(), args.engine, args.compiler)
    else:
        record = json.loads(args.receipt.read_text(), object_pairs_hook=unique_object)
    report = render(record, args.engine, args.compiler)
    if args.program:
        args.receipt.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n")
    print(report)
    print(f"\nReceipt SHA-256 `{sha256(args.receipt.read_bytes()).hexdigest()}`")


if __name__ == "__main__":
    main()
