# SPDX-License-Identifier: Apache-2.0
"""Reopen one CBTP0003 page and compare checked predicates with full unpack."""

import argparse
from hashlib import sha256
import json
from pathlib import Path
from statistics import median
import struct
import subprocess
from tempfile import TemporaryDirectory

from column import ROOT, revision
from test_catalog import BYTES, U64, UTF8, evolved, initial, request
from test_typed_delta import (equality_reply, framed, numeric_payloads, packed_page,
                              page_blocks, range_reply, reseal)

COLUMNS = [(1, U64, False, "account"), (2, UTF8, True, "label"),
           (3, BYTES, True, "payload"), (4, U64, True, "score")]
CASES = {"delta range": 1, "dictionary equality": 2, "nullable packed range": 4}
MODES = {"direct": b"P", "decode": b"D"}
CYCLES = 128
PAIRS = 4
ROWS = 256


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(data):
    return sha256(data).hexdigest()


def fixture(rows=ROWS):
    account = [1_000_000_000 + row * 3 for row in range(rows)]
    labels = [None if row % 11 == 0 else (b"", b"east", b"west", b"east")[row % 4]
              for row in range(rows)]
    blobs = [bytes([row, 0, 0xff]) for row in range(rows)]
    nulls = bytearray((rows + 7) // 8)
    scores = []
    for row in range(rows):
        if row % 7 == 0:
            nulls[row // 8] |= 1 << (row % 8)
            scores.append(0)
        else:
            scores.append((row * 101) % 1024 if row % 13 else 0)
    payloads = numeric_payloads(account, scores, nulls, labels, blobs)
    page = packed_page(evolved(), payloads, COLUMNS)
    bounds = [(0, 0), (7, 31), (63, 127), (512, 1023)]
    replies = {
        1: b"".join(range_reply(account, bytes(len(nulls)), 1_000_000_000 + lo,
                               1_000_000_000 + hi) for lo, hi in bounds),
        2: b"".join(equality_reply(labels, text) for text in [b"", b"east", b"west", b"absent"]),
        4: b"".join(range_reply(scores, nulls, lo, hi) for lo, hi in bounds),
    }
    return page, framed(payloads), replies


def publish(build, root, rows):
    page, payload, replies = fixture(rows)
    for tool, command, argument in [("catalog_tool", "put", initial()),
                                    ("catalog_tool", "add", evolved()),
                                    ("typed_page", "pack", payload)]:
        result = request(build / tool / "program", root, command, argument)
        require(result.returncode == 0 and not result.stdout, f"{command} failed {result.stderr[:240]}")
    require((root / "PAGE").read_bytes() == page, "persisted bytes disagree with the independent codec")
    return page, replies


def probe(program, root, mode, field, expected, timed=False):
    result = subprocess.run([program], cwd=root, input=MODES[mode] + bytes([field, timed]),
                            capture_output=True, timeout=30)
    if expected is None:
        require(result.returncode == 1 and not result.stdout, "corruption accepted or leaked results")
        return
    require(result.returncode == 0, f"{mode} on {field} failed {result.stderr[:240]}")
    elapsed, = struct.unpack_from("<Q", result.stdout)
    require((elapsed > 0) == timed, "unexpected clock reading")
    body = result.stdout[8:]
    require(body == expected * (CYCLES if timed else 1), f"{mode} mask or count mismatch for {field}")
    return dict(mode=mode, elapsed_ns=elapsed, result_sha256=digest(body))


def corruptions(page):
    yield page[:-1]
    yield page[:-1] + bytes([page[-1] ^ 1])
    blocks = page_blocks(page, 4)
    for index, offset in [(0, 32), (1, 64), (2, 16), (3, 32)]:
        # Non-nullable column with a null, invalid text mode, sibling ID,
        # and a nonzero value hidden underneath a newly set null bit.
        changed = bytearray(page)
        start = 56 + sum(8 + len(block) for block in blocks[:index])
        changed[start + offset] ^= 2
        yield reseal(changed)


def checks(build, root):
    program = build / "typed_predicates/program"
    page, replies = publish(build, root, ROWS)
    short = root / "short"
    short.mkdir()
    _, short_replies = publish(build, short, 65)
    for mode in MODES:
        for field in CASES.values():
            probe(program, root, mode, field, replies[field])
            probe(program, short, mode, field, short_replies[field])
    for damaged in corruptions(page):
        (root / "PAGE").write_bytes(damaged)
        for mode in MODES:
            for field in CASES.values():
                probe(program, root, mode, field, None)
    (root / "PAGE").write_bytes(page)
    return page, replies


def order(pair):
    return list(MODES)[::1 if pair % 2 == 0 else -1]


def exercise(compiler, build, root, page, replies):
    program = build / "typed_predicates/program"
    trials = {}
    for case, field in CASES.items():
        trials[case] = [[probe(program, root, mode, field, replies[field], True)
                         for mode in order(pair)] for pair in range(PAIRS)]
    require((root / "PAGE").read_bytes() == page, "fixture changed during trials")
    return dict(schema=1, engine=revision(ROOT), compiler=revision(compiler), rows=ROWS,
                page_sha256=digest(page), page_bytes=len(page), queries=CYCLES * 4,
                program_sha256=digest(program.read_bytes()), trials=trials)


def render(data):
    page, _, replies = fixture()
    require(data["schema"] == 1 and data["rows"] == ROWS and data["page_sha256"] == digest(page)
            and data["page_bytes"] == len(page) and data["queries"] == CYCLES * 4,
            "unexpected typed predicate fixture")
    require(set(data["trials"]) == set(CASES), "missing or extra predicate")
    binary = data["program_sha256"]
    require(len(binary) == 64 and bytes.fromhex(binary).hex() == binary, "bad program digest")
    lines = ["### Checked predicates on a reopened CBTP0003 page", "",
             f"{ROWS} rows · 4 columns · {len(page):,} encoded bytes · {PAIRS} alternating pairs · "
             f"{CYCLES * 4} queries per process. Every count and mask matched the row oracle.", "",
             "| Predicate | Direct µs/query | Full decode µs/query | Direct speed vs decode |",
             "|---|---:|---:|---:|"]
    for case, field in CASES.items():
        pairs = data["trials"][case]
        require(len(pairs) == PAIRS, "wrong pair count")
        timings = {mode: [] for mode in MODES}
        expected = digest(replies[field] * CYCLES)
        for index, pair in enumerate(pairs):
            require([run["mode"] for run in pair] == order(index), "unexpected trial order")
            for run in pair:
                elapsed = run["elapsed_ns"]
                require(type(elapsed) is int and 0 < elapsed < 2**64, "invalid elapsed time")
                require(run["result_sha256"] == expected, "predicate masks disagree with oracle")
                timings[run["mode"]].append(elapsed / (1000 * CYCLES * 4))
        direct, decode = (median(timings[mode]) for mode in MODES)
        lines.append(f"| {case} | {direct:.3f} | {decode:.3f} | {decode / direct:.3f}× |")
    lines.extend(["", "Medians include page and block validation plus result assembly on every "
                  "query. The full decoder materializes all four columns. Both paths exclude "
                  "process startup, allocation, file reads and stdout."])
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("build", type=Path)
    parser.add_argument("output", type=Path, nargs="?")
    args = parser.parse_args()
    with TemporaryDirectory() as work:
        root = Path(work)
        build = args.build.resolve()
        page, replies = checks(build, root)
        if args.output is not None:
            receipt = exercise(args.compiler.resolve(), build, root, page, replies)
            summary = render(receipt)
            args.output.write_text(json.dumps(receipt, indent=2) + "\n")
            print(summary)
