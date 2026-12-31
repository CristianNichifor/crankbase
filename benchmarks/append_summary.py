# SPDX-License-Identifier: Apache-2.0
"""Render validated append-matrix evidence as concise Markdown."""

import statistics
COLUMNS = 1500
ROW_BYTES = COLUMNS * 8
PAGE_BYTES = 256 * ROW_BYTES
MATRIX = {
    "tail": [(256, 1, n) for n in (1, 8, 64, 255, 256, 257)],
    "segments": [(4096, n, 1) for n in (1, 2, 4, 8, 16)],
    "history": [(n, 1, 1) for n in (256, 1024, 4096, 16384, 65536)],
}
SMOKE = {"tail": [(256, 1, n) for n in (1, 256, 257)], "segments": [(512, 2, 1)]}


def render_appends(data):
    profile = data.get("profile")
    axes = MATRIX if profile == "matrix" else SMOKE if profile == "smoke" else None
    if axes is None or data.get("columns") != COLUMNS:
        raise ValueError("unsupported append profile or column count")
    rounds = 3 if profile == "matrix" else 1
    expected = {(axis, rows, segments, added) for axis, cases in axes.items()
                for rows, segments, added in cases}
    groups, seen = {}, set()
    if not isinstance(data.get("cases"), list):
        raise ValueError("append cases are missing")
    for case in data["cases"]:
        if not isinstance(case, dict):
            raise ValueError("append case is invalid")
        key = (case.get("axis"), case.get("prior_rows"), case.get("prior_segments"),
               case.get("append_rows"))
        round_no = case.get("round")
        if key not in expected or type(round_no) is not int or not 1 <= round_no <= rounds:
            raise ValueError("unexpected append group or round")
        if (key, round_no) in seen:
            raise ValueError("duplicate append round")
        seen.add((key, round_no))
        axis, prior, segments, added = key
        if prior % segments or (prior // segments) % 256:
            raise ValueError("prior segments must contain whole pages")
        append_pages = (added + 255) // 256
        pages = prior // 256 + append_pages
        logical = (prior + added) * ROW_BYTES
        padding = pages * PAGE_BYTES - logical
        files = {"MANIFEST": 72 + 32 * (segments + 1)}
        prior_segment_bytes = 80 + (prior // segments // 256) * PAGE_BYTES
        files.update({f"s{i:016x}": prior_segment_bytes for i in range(1, segments + 1)})
        files[f"s{segments + 1:016x}"] = 80 + append_pages * PAGE_BYTES
        snapshot = sum(files.values())
        prior_snapshot = 72 + 32 * segments + segments * prior_segment_bytes
        shape = (logical, pages, padding, snapshot, prior * ROW_BYTES, snapshot - prior_snapshot)
        measured = tuple(case.get(name) for name in ("logical_bytes", "pages", "padding_bytes",
                                                       "snapshot_bytes", "prior_payload_bytes",
                                                       "net_growth_bytes"))
        if measured != shape or case.get("files") != files:
            raise ValueError("recorded file lengths or growth disagree with calculated layout")
        samples = case.get("samples")
        if not isinstance(samples, list):
            raise ValueError("append samples are missing")
        stage_times = {}
        for sample in samples:
            if not isinstance(sample, dict):
                raise ValueError("append sample is invalid")
            stage = sample.get("stage")
            if stage in ("append", "retry"):
                elapsed = sample.get("elapsed_ns")
                if type(elapsed) is not int or elapsed <= 0 or stage in stage_times:
                    raise ValueError("append and retry need one positive duration each")
                stage_times[stage] = elapsed / 1_000_000
        if set(stage_times) != {"append", "retry"}:
            raise ValueError("append and retry samples are incomplete")
        groups.setdefault(key, []).append((round_no, padding, shape[-1],
                                           stage_times["append"], stage_times["retry"]))
    if set(groups) != expected or len(seen) != len(expected) * rounds:
        raise ValueError("append matrix has missing groups or rounds")
    lines = [f"## Persisted append costs ({profile})", "",
             "Medians use the recorded rounds. Padding and net growth are calculated from the file layout.",
             "", "| Axis | Prior rows | Prior segments | Append rows | Padding (bytes) | Net growth (bytes) | Append median (ms) | Retry median (ms) |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for axis in axes:
        for prior, segments, added in axes[axis]:
            group = sorted(groups[(axis, prior, segments, added)])
            if [entry[0] for entry in group] != list(range(1, rounds + 1)):
                raise ValueError("append rounds are duplicated or missing")
            padding, growth = group[0][1:3]
            append_ms = statistics.median(entry[3] for entry in group)
            retry_ms = statistics.median(entry[4] for entry in group)
            lines.append(f"| {axis} | {prior:,} | {segments} | {added:,} | {padding:,} | {growth:,} | {append_ms:.3f} | {retry_ms:.3f} |")
    return "\n".join(lines) + "\n"
