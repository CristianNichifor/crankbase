# SPDX-License-Identifier: Apache-2.0
"""Reconstruct the adaptive block and replay its native timing receipt."""

from hashlib import sha256
from itertools import groupby
import json
from statistics import median
import struct
import subprocess
import sys

from summary import require

MASK = (1 << 64) - 1
ROUNDS, CALLS = 8, 256


def block(rows, tag, payload):
    body = [rows * 256 + tag, *payload]
    state = 14695981039346656037
    for word in body:
        state = (state ^ word) * 1099511628211 & MASK
    return [*body, state]


def packed(values, width):
    bits = sum(v << (width * i) for i, v in enumerate(values))
    return [(bits >> shift) & MASK for shift in range(0, width * len(values), 64)]


def candidates(values):
    """Enumerate all applicable modes, including those larger than plain."""
    rows = len(values)
    yield "plain", block(rows, 64, values)
    low = min(values)
    if low == max(values):
        yield "constant", block(rows, 65, [low]) if low else block(rows, 0, [])
    runs = [word for key, group in groupby(values) for word in (len(list(group)), key)]
    yield "runs", block(rows, 66, runs)
    width = max(values).bit_length()
    if 0 < width < 64:
        yield "packed", block(rows, width, packed(values, width))
    width = (max(values) - low).bit_length()
    if low and 0 < width < 64:
        yield "frame", block(rows, 66 + width, [low, *packed([v - low for v in values], width)])


def corpus():
    seed = 0xcb05
    random = []
    for _ in range(256):
        seed = (6364136223846793005 * seed + 1) & MASK
        random.append(seed)
    yield "Zero", [0] * 256
    yield "Constant", [MASK] * 256
    yield "Clustered", [MASK - i // 64 for i in range(256)]
    yield "Alternating", [i % 2 for i in range(256)]
    yield "Skewed", [v if i % 16 == 0 else 0 for i, v in enumerate(random)]
    yield "Random 10-bit", [v >> 54 for v in random]
    yield "High baseline", [MASK - (v >> 54) for v in random]
    yield "Random 64-bit", random
    yield "Tail", random[:17]


def digest(words):
    return sha256(struct.pack(f"<{len(words)}Q", *words)).hexdigest()


def describe(name, values):
    choices = dict(candidates(values))
    codec = min(choices, key=lambda mode: len(choices[mode]))
    words = choices[codec]
    return dict(name=name, rows=len(values), raw_bytes=8 * len(values), codec=codec,
                candidate_bytes={key: 8 * len(v) for key, v in choices.items()},
                encoded_bytes=8 * len(words), input_sha256=digest(values), encoded_sha256=digest(words)), words


def collect(trial):
    samples = []
    for name, values in corpus():
        case, words = describe(name, values)
        args = [len(values), len(words), *values, *words]
        output = subprocess.check_output([trial], text=True, input=" ".join(map(str, args)), timeout=30)
        case["rounds"] = [list(map(int, row.split())) for row in output.splitlines()]
        samples.append(case)
    return dict(cases=samples, header_bytes=8, checksum_bytes=8, scratch_array_bytes=0,
                max_encoded_buffer_bytes=258 * 8, max_decoded_buffer_bytes=256 * 8)


def render(data):
    require({k: v for k, v in data.items() if k != "cases"} ==
            dict(header_bytes=8, checksum_bytes=8, scratch_array_bytes=0,
                 max_encoded_buffer_bytes=2064, max_decoded_buffer_bytes=2048),
            "adaptive codec memory accounting differs")
    lines = ["### Adaptive column blocks", "",
             "| Input | Rows | Selected | Raw B | Stored B | Raw / stored | Encode ns | Decode ns |",
             "| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: |"]
    for case, (name, values) in zip(data["cases"], corpus(), strict=True):
        expected, _ = describe(name, values)
        require({k: v for k, v in case.items() if k != "rounds"} == expected,
                "adaptive codec choice or encoded words differ")
        rounds = case["rounds"]
        require(len(rounds) == ROUNDS, "incomplete adaptive trial")
        for i, row in enumerate(rounds):
            require(len(row) == 4 and row[:2] == [i, CALLS] and all(type(v) is int for v in row)
                    and all(0 < ns < 2**64 for ns in row[2:]), "invalid adaptive timing sample")
        encode, decode = [median(row[k] for row in rounds) / CALLS for k in (2, 3)]
        raw, stored = case["raw_bytes"], case["encoded_bytes"]
        lines.append(f"| {name} | {len(values)} | {case['codec']} | {raw} | {stored} | "
                     f"{raw/stored:.2f}× | {encode:.1f} | {decode:.1f} |")
    lines += ["", "Each block includes an 8-byte header and an 8-byte checksum. Caller buffers "
              "need up to 2,064 encoded and 2,048 decoded bytes. The codec uses scalar locals and "
              "no scratch arrays. Each time is a median of eight 256-call means on a repeated "
              "in-memory block. Encoding includes selection. Decoding includes validation. "
              "These sizes exclude segment metadata, indexes and the journal."]
    return "\n".join(lines)


if __name__ == "__main__":
    data = collect(sys.argv[1])
    render(data)
    print(json.dumps(data, indent=2))
