# SPDX-License-Identifier: Apache-2.0
"""Collect or replay deterministic native sparse dictionary byte evidence."""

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
from test_sparse_dictionary import encode


def cells(raw):
    """Read the independent raw fixture's bitmap, little-endian offsets and bytes."""
    offsets = struct.unpack_from("<257H", raw, 32)
    data = raw[32 + 257 * 2:]
    return [None if raw[i // 8] & (1 << (i % 8)) else data[a:b]
            for i, (a, b) in enumerate(zip(offsets, offsets[1:]))]


@lru_cache(maxsize=1)
def _oracle():
    base = model.summary()
    stats = Counter()
    categories, variables = set(), set()
    blocks = []
    for i, (raw, direct) in enumerate(zip(model.blocks(), model.blocks(compact=True), strict=True)):
        column = i % model.COLUMNS
        if column < model.NUMERIC_COLUMNS:
            kind = ("metadata_integer" if column < model.METADATA_COLUMNS else
                    "integer" if column % 2 else "float")
            stats[kind + "_bytes"] += len(direct) - 9  # mode and encoded length
            blocks.append(direct)
            continue

        values = cells(raw)
        for value in values:
            if value is not None:
                if len(value) == 5:
                    categories.add(value)
                    stats["categorical_bytes"] += len(value)
                else:
                    variables.add(value)
                    stats["variable_bytes"] += len(value)

        block = encode(values)
        blocks.append(block)
        if block[0] & 128:
            if len(block) >= len(direct):
                raise ValueError("dictionary did not save space")
            stats["dictionary_blocks"] += 1
            cursor = 1 + (32 if block[0] & 127 == 2 else 0)
            count = block[cursor]
            stats["dictionary_entries"] += count
            cursor += 1
            for _ in range(count):
                size = block[cursor]
                stats["dictionary_bytes"] += size
                cursor += 1 + size
            present = len(values) - values.count(None)
            stats["literal_bytes"] += len(block) - cursor - present
            stats["dictionary_references"] += sum(tag >= 129 for tag in block[cursor:cursor + present])
        else:
            if block != direct:
                raise ValueError("non-dictionary block differs from compact")
            stats["direct_blocks"] += 1
            stats["literal_bytes"] += sum(len(v) for v in values if v is not None)

    wire = b"".join(blocks)
    # Count one dictionary count byte per selected block and one length per entry.
    overhead = stats["dictionary_blocks"] + stats["dictionary_entries"]
    metadata = base["compact_metadata_bytes"] + overhead
    payload = base["density_bytes"] + stats["literal_bytes"] + stats["dictionary_bytes"]
    if metadata + payload != len(wire):
        raise ValueError("sparse stream byte accounting")
    result = {k: base[k] for k in ("seed", "pages", "rows", "rows_per_page", "columns",
                                  "counts", "logical_bytes", "compact_bytes", "compact_sha256",
                                  "compact_metadata_bytes", "density_bytes", "sparse_value_bytes")}
    result.update(stats)
    result.update(raw_sha256=base["sha256"], raw_bytes=base["wire_bytes"],
                  native_sha256=sha256(wire).hexdigest(), native_bytes=len(wire),
                  dictionary_metadata_bytes=overhead, direct_blocks=stats["direct_blocks"],
                  metadata_bytes=metadata, payload_bytes=payload,
                  unique_categories=len(categories), unique_variables=len(variables),
                  savings_bytes=base["compact_bytes"] - len(wire))
    return wire, result


def summary():
    return copy.deepcopy(_oracle()[1])


def verify_stream(raw):
    if raw != _oracle()[0]:
        raise ValueError("native sparse stream differs from the independent byte model")


def collect(program, engine, compiler):
    raw = subprocess.check_output([program], timeout=120)
    verify_stream(raw)
    return dict(schema=1, profile="realistic_sparse", engine=engine, compiler=compiler,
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
    if type(record["schema"]) is not int or record["schema"] != 1 or record["profile"] != "realistic_sparse":
        raise ValueError("wrong schema or profile")
    m = summary()
    if json.dumps(record["mixed"], sort_keys=True, allow_nan=False) != json.dumps(m, sort_keys=True):
        raise ValueError("receipt differs from oracle")
    logical, compact, native = m["logical_bytes"], m["compact_bytes"], m["native_bytes"]
    integers = m["metadata_integer_bytes"] + m["integer_bytes"]
    sparse_only = compact - m["density_bytes"] - model.PAGES * model.NUMERIC_COLUMNS * 9
    return f"""## Mixed columns with page-local sparse dictionaries

The native stream matches the oracle across {m['rows']:,} rows and {m['columns']:,} columns.
The fixture has {m['counts']['null']:,} nulls, {m['counts']['categorical']:,} categorical
values from {m['unique_categories']} categories and {m['unique_variables']:,} distinct variable strings.

| Stream component | Compact bytes | Dictionary bytes |
|---|---:|---:|
| Metadata integers | {m['metadata_integer_bytes']:,} | {m['metadata_integer_bytes']:,} |
| Other integers | {m['integer_bytes']:,} | {m['integer_bytes']:,} |
| Float bits | {m['float_bytes']:,} | {m['float_bytes']:,} |
| Literal strings | {m['sparse_value_bytes']:,} | {m['literal_bytes']:,} |
| Dictionary values | 0 | {m['dictionary_bytes']:,} |
| All framing, bitmaps, lengths and tags | {m['compact_metadata_bytes']:,} | {m['metadata_bytes']:,} |
| **Total** | **{compact:,}** | **{native:,}** |

{m['dictionary_blocks']:,} blocks used dictionaries and {m['direct_blocks']:,} stayed direct.
{m['dictionary_entries']:,} entries served {m['dictionary_references']:,} references.
Savings after {m['dictionary_metadata_bytes']:,} additional metadata bytes were
**{m['savings_bytes']:,} bytes ({m['savings_bytes']/compact:.2%})**.
Against {logical:,} logical value bytes, the ratio changed from {logical/compact:.3f}× to {logical/native:.3f}×.

### Where the bytes remain

On the compact baseline, removing all integer payload would reach {logical/(compact-integers):.3f}×.
Removing every numeric block including its headers would reach {logical/sparse_only:.3f}×.
Variable strings alone occupy {m['variable_bytes']:,} bytes. The entire 5× budget is
{logical//5:,} bytes and the 8× budget is {logical//8:,} bytes.
These are fixture byte counts and hypothetical bounds. No throughput or on-disk database size was measured.

Native stream SHA-256 `{m['native_sha256']}`"""


def unique_object(pairs):
    result = dict(pairs)
    if len(pairs) != len(result):
        raise ValueError("duplicate JSON field")
    return result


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
