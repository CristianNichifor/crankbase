# SPDX-License-Identifier: Apache-2.0
"""Collect and replay an offline Zstd comparison on four 512 KiB columns."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import random
import re
from statistics import median
import struct
import subprocess

from summary import require

try:
    from compression import zstd
except ImportError:
    zstd = None

ROWS = 65536
SIZE = ROWS * 8
BOUND = SIZE + SIZE // 256
BUDGET = 4 * 1024 * 1024
REPOSITORY = "CristianNichifor/crankbase"
VARIANTS = (("raw", 1), ("shuffled", 1), ("raw", 3), ("shuffled", 3))


def columns():
    yield "timestamp", struct.pack(f"<{ROWS}Q", *(1700000000000000 + i * 1000 for i in range(ROWS)))
    yield "entropy", random.Random(0xCB05).randbytes(SIZE)
    yield "clustered", struct.pack(f"<{ROWS}Q", *(i // 256 for i in range(ROWS)))
    # Synthetic binary64 words, including signed zeros and NaN payloads.
    special = [0, 1 << 63, 1, 0x7FF0000000000000, 0xFFF0000000000000, 0x7FF8000000000042]
    values = special + [0x3FF0000000000000 + ((i * 37) % 4096 << 40) for i in range(len(special), ROWS)]
    yield "float-bits", struct.pack(f"<{ROWS}Q", *values)


def schedule():
    # Test admission independently of timed samples. Each variant then
    # occupies each position once in the four high-budget rounds.
    for budget in (256 * 1024, 512 * 1024):
        for layout, level in VARIANTS:
            yield layout, level, budget
    for i in range(len(VARIANTS)):
        for layout, level in VARIANTS[i:] + VARIANTS[:i]:
            yield layout, level, BUDGET


def digest(data):
    return sha256(data).hexdigest()


def filename(name, layout, level):
    return f"{name}-{layout}-{level}.zst"


def decode(path, frame):
    # A separate decoder, outside cold_zstd, verifies the exact saved bytes.
    if zstd is not None:
        try:
            decoder = zstd.ZstdDecompressor(options={zstd.DecompressionParameter.window_log_max: 20})
            data = decoder.decompress(frame, SIZE + 1)
            require(decoder.eof and not decoder.unused_data, "incomplete or trailing Zstd frame")
            return data
        except zstd.ZstdError as error:
            raise ValueError("invalid Zstd frame") from error
    # The CLI decodes concatenated frames by default. Require one frame
    # and zero skippable frames before comparing bounded output.
    listing = subprocess.check_output(["zstd", "-ql", "--", path], timeout=10).splitlines()
    require(len(listing) == 2 and listing[0].split()[:2] == [b"Frames", b"Skips"]
            and listing[1].split()[:2] == [b"1", b"0"], "unexpected Zstd frame count")
    with subprocess.Popen(["zstd", "-qdc", "-M1MB", "--", path], stdout=subprocess.PIPE) as child:
        data = child.stdout.read(SIZE + 1)
        if len(data) > SIZE:
            child.kill()
        require(child.wait(timeout=10) == 0, "zstd CLI decode failed")
        return data


def collect(out, directory, engine, compiler):
    require(os.environ.get("GITHUB_ACTIONS") == "true" and os.environ["GITHUB_REPOSITORY"] == REPOSITORY,
            "collect only in CrankBase CI")
    for key, sha in (("ENGINE_REV", engine), ("COMPILER_REV", compiler)):
        require(os.environ.get(key, sha) == sha, f"unexpected {key}")
    control = out / "cold_zstd"
    shuffle = out / "byte_shuffle_tool/program"
    directory.mkdir(parents=True)
    names = (line.partition(":")[2].strip() for line in Path("/proc/cpuinfo").read_text().splitlines()
             if line.startswith("model name"))
    host = dict(kernel=platform.release(), machine=platform.machine(), python=platform.python_version(),
                cpu=next(names, "unavailable"))
    cases = []
    for name, raw in columns():
        shuffled = subprocess.check_output([shuffle], input=b"S\x08" + raw, timeout=30)
        require(shuffled == b"".join(raw[i::8] for i in range(8)), "native byte shuffle differs")
        restored = subprocess.check_output([shuffle], input=b"U\x08" + shuffled, timeout=30)
        require(restored == raw, "native inverse differs")
        samples = []
        for layout, level, budget in schedule():
            result = subprocess.run([control, str(level), str(budget)], input=raw if layout == "raw" else shuffled,
                                    capture_output=True, timeout=30)
            require(result.returncode in (0, 3),
                    f"Zstd control failed for {name} {layout} L{level} with {budget} B: {result.stderr[:160]!r}")
            if result.returncode == 0:
                require(0 < len(result.stdout) <= BOUND, "invalid Zstd output size")
                path = directory / filename(name, layout, level)
                if path.exists():
                    require(result.stdout == path.read_bytes(), "changed compressed bytes on repeat")
                else:
                    path.write_bytes(result.stdout)
            else:
                require(not result.stdout, "unexpected payload on refusal")
            samples.append(dict(layout=layout, exit=result.returncode, sha256=digest(result.stdout),
                                metrics=json.loads(result.stderr)))
        cases.append(dict(name=name, raw_sha256=digest(raw), shuffled_sha256=digest(shuffled),
                          restored_sha256=digest(restored), samples=samples))
    return dict(version=1, engine=engine, compiler=compiler, repository=REPOSITORY,
                run_id=os.environ["GITHUB_RUN_ID"], attempt=os.environ["GITHUB_RUN_ATTEMPT"],
                host=host, binary_sha256=dict(cold_zstd=digest(control.read_bytes()),
                                             byte_shuffle_tool=digest(shuffle.read_bytes())), cases=cases)


def sample_metrics(sample, layout, level, budget, frame, contexts):
    require(set(sample) == {"layout", "exit", "sha256", "metrics"} and sample["layout"] == layout
            and type(sample["exit"]) is int, "unexpected sample")
    m = sample["metrics"]
    version = m["zstd_version"]
    require(isinstance(version, str) and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version),
            "invalid Zstd version")
    for field in ("level", "input_bytes", "workspace_limit_bytes", "workspace_allocated_bytes",
                  "encoder_workspace_bytes", "decoder_workspace_bytes"):
        require(type(m[field]) is int, "invalid control metric")
    encoder, decoder = m["encoder_workspace_bytes"], m["decoder_workspace_bytes"]
    require(0 < encoder <= BUDGET and 0 < decoder <= BUDGET, "invalid context estimates")
    for key, value in (("version", version), ("decoder", decoder), (level, encoder)):
        require(contexts.setdefault(key, value) == value, "inconsistent Zstd library or context")
    need = max(encoder, decoder)
    common = dict(level=level, input_bytes=SIZE, workspace_limit_bytes=budget, zstd_version=version,
                  encoder_workspace_bytes=encoder, decoder_workspace_bytes=decoder)
    if need > budget:
        require(sample["exit"] == 3 and sample["sha256"] == digest(b"")
                and m == dict(common, workspace_allocated_bytes=0, reason="insufficient_workspace"),
                "incorrect workspace refusal")
        return None
    for field in ("compressed_bytes", "roundtrip_bytes", "destination_limit_bytes", "encode_ns", "decode_ns"):
        require(type(m[field]) is int and 0 < m[field] < 2**64, f"invalid {field}")
    require(sample["exit"] == 0 and sample["sha256"] == digest(frame) and m["roundtrip"] is True
            and m == dict(common, workspace_allocated_bytes=need, roundtrip=True, roundtrip_bytes=SIZE,
                          compressed_bytes=len(frame), destination_limit_bytes=BOUND,
                          encode_ns=m["encode_ns"], decode_ns=m["decode_ns"]), "Zstd sample mismatch")
    return m


def render(data, directory, engine, compiler, run_id=None, attempt=None):
    require(type(data["version"]) is int and data["version"] == 1 and data["repository"] == REPOSITORY,
            "unexpected receipt version or repository")
    for key, sha in (("engine", engine), ("compiler", compiler)):
        require(re.fullmatch("[0-9a-f]{40}", sha) and data[key] == sha, f"unexpected {key} revision")
    for key, value in (("run_id", run_id), ("attempt", attempt)):
        require(re.fullmatch("[1-9][0-9]*", data[key]) and (value is None or value == data[key]),
                f"unexpected {key}")
    binaries = data["binary_sha256"]
    require(set(binaries) == {"cold_zstd", "byte_shuffle_tool"} and len(set(binaries.values())) == 2
            and all(re.fullmatch("[0-9a-f]{64}", v) for v in binaries.values()), "invalid control hashes")
    host = data["host"]
    require(set(host) == {"kernel", "machine", "python", "cpu"}
            and all(isinstance(v, str) and v.isprintable() and v for v in host.values()), "invalid host")
    inputs = list(columns())
    expected = {filename(name, layout, level) for name, _ in inputs for layout, level in VARIANTS}
    require(directory.is_dir() and not directory.is_symlink() and {p.name for p in directory.iterdir()} == expected,
            "compressed file set differs")
    rows, contexts = [], {}
    for case, (name, raw) in zip(data["cases"], inputs, strict=True):
        planes = b"".join(raw[i::8] for i in range(8))
        require(case["name"] == name and case["raw_sha256"] == case["restored_sha256"] == digest(raw)
                and case["shuffled_sha256"] == digest(planes), "column or shuffle digest differs")
        frames = {}
        timings = {pair: [] for pair in VARIANTS}
        for layout, level in VARIANTS:
            path = directory / filename(name, layout, level)
            require(path.is_file() and not path.is_symlink() and 0 < path.stat().st_size <= BOUND,
                    "invalid compressed file")
            frame = path.read_bytes()
            require(decode(path, frame) == (raw if layout == "raw" else planes), "decoded column differs")
            frames[layout, level] = frame
        for sample, (layout, level, budget) in zip(case["samples"], schedule(), strict=True):
            metrics = sample_metrics(sample, layout, level, budget, frames[layout, level], contexts)
            if budget == BUDGET:
                timings[layout, level].append(metrics)
        for (layout, level), samples in timings.items():
            size = len(frames[layout, level])
            encode, decode_ns = [median(m[key] for m in samples) for key in ("encode_ns", "decode_ns")]
            rows.append(f"| {name} | {layout} | {level} | {size:,} | {SIZE/size:.3f}× | "
                        f"{encode/1000:.1f} | {decode_ns/1000:.1f} |")
    lines = ["## Offline Zstd control", "",
             f"CrankBase `{engine[:12]}` · Crank `{compiler[:12]}` · Zstd {contexts['version']} · "
             f"run {data['run_id']} attempt {data['attempt']}", "",
             "| 65,536 values | Layout | Level | Stored B | Raw / stored | Encode µs | Decode µs |",
             "| --- | --- | ---: | ---: | ---: | ---: | ---: |", *rows, "",
             "| Level | Encoder B | Decoder B | 256 KiB | 512 KiB | 4 MiB |",
             "| ---: | ---: | ---: | --- | --- | --- |"]
    for level in (1, 3):
        required = max(contexts[level], contexts["decoder"])
        results = ["Refused" if required > size else "Accepted" for size in (262144, 524288, BUDGET)]
        lines.append(f"| {level} | {contexts[level]:,} | {contexts['decoder']:,} | " + " | ".join(results) + " |")
    lines += ["", "Each input is one synthetic 524,288-byte column. A shared context allocation reserves "
              "the larger estimate. It excludes two 524,288-byte arrays, the 526,336-byte destination and process overhead.",
              "", "Times are medians of four single calls in fresh processes at the 4 MiB budget. "
              "They exclude process startup, allocation, shuffle, inverse, validation and disk I/O. "
              "Stored bytes cover one Zstd frame only. These observations do not establish database "
              "compression, query throughput or persistent format support."]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", required=True)
    parser.add_argument("--compiler", required=True)
    parser.add_argument("--receipt", required=True, type=Path)
    parser.add_argument("--collect", type=Path)
    parser.add_argument("--run-id")
    parser.add_argument("--attempt")
    args = parser.parse_args()
    directory = args.receipt.parent / "cold-data"
    try:
        if args.collect:
            data = collect(args.collect, directory, args.engine, args.compiler)
        else:
            require(args.receipt.is_file() and not args.receipt.is_symlink()
                    and args.receipt.stat().st_size <= 1024 * 1024, "invalid receipt file")
            data = json.loads(args.receipt.read_bytes())
        report = render(data, directory, args.engine, args.compiler, args.run_id, args.attempt)
        if args.collect:
            with args.receipt.open("x") as sink:
                json.dump(data, sink, indent=2)
                sink.write("\n")
        print(report)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
