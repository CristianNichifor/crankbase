# SPDX-License-Identifier: Apache-2.0
"""Render validated append evidence as concise Markdown."""

import statistics

if __package__:
    from .oracle import expected
else:
    from oracle import expected

COLUMNS = 1500
ROW_BYTES = COLUMNS * 8
PAGE_BYTES = 256 * ROW_BYTES
MATRIX = {
    "tail": [(256, 1, n) for n in (1, 8, 64, 255, 256, 257)],
    "segments": [(4096, n, 1) for n in (1, 2, 4, 8, 16)],
    "history": [(n, 1, 1) for n in (256, 1024, 4096, 16384, 65536)],
}
SMOKE = {"tail": [(256, 1, n) for n in (1, 256, 257)], "segments": [(512, 2, 1)]}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def build_summary(builds):
    result = []
    for name in ("loader", "reader"):
        build = builds.get(name)
        require(isinstance(build, dict), f"{name} build evidence is missing")
        size = build.get("bytes")
        flags = build.get("flags")
        require(type(size) is int and size > 0, f"{name} binary size is invalid")
        require(isinstance(flags, list) and "--memory-limit" in flags,
                f"{name} memory limit is missing")
        at = flags.index("--memory-limit")
        require(at + 1 < len(flags), f"{name} memory limit is incomplete")
        result.append(f"{name.title()} {size:,} B / {flags[at + 1]}")
    return ", ".join(result)


def sample_map(case, segments, added):
    samples = case.get("samples")
    require(isinstance(samples, list), "append samples are missing")
    found = {}
    for sample in samples:
        require(isinstance(sample, dict), "append sample is invalid")
        stage = sample.get("stage")
        require(stage in ("prepare", "append", "retry", "reopen_and_scan_after_append",
                          "reopen_and_scan_after_retry"), "unknown append sample stage")
        if stage == "prepare":
            found.setdefault("prepare", []).append(sample)
        else:
            require(stage not in found, "duplicate append or reopen sample")
            found[stage] = sample
        elapsed, rss, fs_outputs, stdout = (sample.get("elapsed_ns"), sample.get("peak_rss_kib"),
                                            sample.get("fs_outputs"), sample.get("stdout"))
        require(type(elapsed) is int and elapsed > 0, f"{stage} elapsed time is invalid")
        require(type(rss) is int and rss > 0, f"{stage} peak RSS is invalid")
        require(type(fs_outputs) is int and fs_outputs >= 0, f"{stage} fs_outputs is invalid")
        require(isinstance(stdout, str), f"{stage} stdout is invalid")
    require(len(found.get("prepare", [])) == segments, "prepare count does not match prior segments")
    required = {"append", "retry", "reopen_and_scan_after_append", "reopen_and_scan_after_retry"}
    require(set(found) == required | {"prepare"}, "append, retry, or reopen samples are incomplete")
    sequence = f"{segments + 1}\n"
    require(found["append"]["stdout"] == sequence and found["retry"]["stdout"] == sequence,
            "append and retry acknowledgements do not match")
    expected_scan = expected(added + case["prior_rows"]).decode("ascii")
    first = found["reopen_and_scan_after_append"]["stdout"]
    second = found["reopen_and_scan_after_retry"]["stdout"]
    require(first == second == expected_scan, "reopen scan outputs differ from oracle")
    return found


def render_appends(data):
    require(isinstance(data, dict), "append evidence must be an object")
    profile = data.get("profile")
    axes = MATRIX if profile == "matrix" else SMOKE if profile == "smoke" else None
    require(axes is not None and data.get("columns") == COLUMNS,
            "unsupported append profile or column count")
    rounds = 3 if profile == "matrix" else 1
    expected_groups = {(axis, rows, segments, added) for axis, cases in axes.items()
                      for rows, segments, added in cases}
    groups, seen = {}, set()
    require(isinstance(data.get("cases"), list), "append cases are missing")
    for case in data["cases"]:
        require(isinstance(case, dict), "append case is invalid")
        key = (case.get("axis"), case.get("prior_rows"), case.get("prior_segments"),
               case.get("append_rows"))
        round_no = case.get("round")
        require(key in expected_groups and type(round_no) is int and 1 <= round_no <= rounds,
                "unexpected append group or round")
        require((key, round_no) not in seen, "duplicate append round")
        seen.add((key, round_no))
        axis, prior, segments, added = key
        require(prior % segments == 0 and (prior // segments) % 256 == 0,
                "prior segments must contain whole pages")
        append_pages = (added + 255) // 256
        pages = prior // 256 + append_pages
        logical = (prior + added) * ROW_BYTES
        padding = pages * PAGE_BYTES - logical
        files = {"MANIFEST": 72 + 32 * (segments + 1)}
        prior_segment = 80 + (prior // segments // 256) * PAGE_BYTES
        files.update({f"s{i:016x}": prior_segment for i in range(1, segments + 1)})
        files[f"s{segments + 1:016x}"] = 80 + append_pages * PAGE_BYTES
        snapshot = sum(files.values())
        before = 72 + 32 * segments + segments * prior_segment
        shape = (logical, pages, padding, snapshot, prior * ROW_BYTES, snapshot - before)
        measured = tuple(case.get(name) for name in ("logical_bytes", "pages", "padding_bytes",
                                                       "snapshot_bytes", "prior_payload_bytes",
                                                       "net_growth_bytes"))
        require(measured == shape and case.get("files") == files,
                "recorded file lengths or growth disagree with calculated layout")
        digest = case.get("manifest_sha256")
        require(isinstance(digest, str) and len(digest) == 64 and
                all(char in "0123456789abcdef" for char in digest), "manifest digest is invalid")
        samples = sample_map(case, segments, added)
        groups.setdefault(key, []).append((round_no, padding, shape[-1], added * ROW_BYTES,
                                           digest, samples))
    require(set(groups) == expected_groups and len(seen) == len(expected_groups) * rounds,
            "append matrix has missing groups or rounds")
    builds = build_summary(data.get("builds", {}))
    lines = [f"## Persisted append costs ({profile})", "", f"Builds include {builds}.",
             "Append amplification is net file growth divided by logical append payload.",
             "Values are medians. `fs_outputs` counts OS output operations. Reopens use fresh processes with warm caches.",
             "Retry output matches append output. Both reopen scans match the independent oracle.",
             "", "| Axis | Prior rows | Prior segments | Append rows | Padding B | Growth B | Amplification | Append / retry ms |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    details = ["", "<details>", "<summary>Per-case process details</summary>", "",
               "| Axis | Prior rows / segments | Append rows | fs_outputs append / retry | Retry output | Manifest SHA | Reopen after append ms / RSS KiB | Reopen after retry ms / RSS KiB |",
               "| --- | ---: | ---: | ---: | ---: | --- | ---: | ---: |"]
    for axis, cases in axes.items():
        for prior, segments, added in cases:
            group = sorted(groups[(axis, prior, segments, added)])
            require([item[0] for item in group] == list(range(1, rounds + 1)),
                    "append rounds are duplicated or missing")
            require(len({item[4] for item in group}) == 1, "manifest digests differ across rounds")
            values = [item[5] for item in group]
            append_ms = statistics.median(sample["append"]["elapsed_ns"] for sample in values) / 1e6
            retry_ms = statistics.median(sample["retry"]["elapsed_ns"] for sample in values) / 1e6
            amplification = group[0][2] / group[0][3]
            lines.append(f"| {axis} | {prior:,} | {segments} | {added:,} | {group[0][1]:,} | {group[0][2]:,} | {amplification:.3f}× | {append_ms:.3f} / {retry_ms:.3f} |")
            append_fs = statistics.median(sample["append"]["fs_outputs"] for sample in values)
            retry_fs = statistics.median(sample["retry"]["fs_outputs"] for sample in values)
            retry_output = values[0]["retry"]["stdout"].strip()
            append_reopen_ms = statistics.median(sample["reopen_and_scan_after_append"]["elapsed_ns"] for sample in values) / 1e6
            retry_reopen_ms = statistics.median(sample["reopen_and_scan_after_retry"]["elapsed_ns"] for sample in values) / 1e6
            append_reopen_rss = statistics.median(sample["reopen_and_scan_after_append"]["peak_rss_kib"] for sample in values)
            retry_reopen_rss = statistics.median(sample["reopen_and_scan_after_retry"]["peak_rss_kib"] for sample in values)
            details.append(f"| {axis} | {prior:,} / {segments} | {added:,} | {append_fs:,.0f} / {retry_fs:,.0f} | `{retry_output}` | `{group[0][4][:12]}` | {append_reopen_ms:.3f} / {append_reopen_rss:,.0f} | {retry_reopen_ms:.3f} / {retry_reopen_rss:,.0f} |")
    lines.extend([*details, "", "</details>"])
    return "\n".join(lines) + "\n"
