# SPDX-License-Identifier: Apache-2.0
"""Validate grouped acknowledgements and reconstruct reported latency from raw samples."""

import math


def timing_stats(values):
    ordered = sorted(values)

    def percentile(p):
        return ordered[math.ceil(p * len(ordered) / 100) - 1] if ordered else None

    return {"count": len(values), "p50_ns": percentile(50), "p95_ns": percentile(95),
            "max_ns": percentile(100)}


def ms(value):
    return "—" if value is None else f"{value / 1e6:.3f}"


def render(data, fresh=None):
    count = {"smoke": 16, "sample": 128}[data["profile"]]
    groups = data["groups"]
    if data["frames"] != count or [g["group_size"] for g in groups] != [1, 4, 16]:
        raise ValueError("unexpected session workload")
    store = groups[0]["store"]
    if store["wal_sha256"] != data["frames_sha256"] or store["wal_bytes"] != count * 80:
        raise ValueError("session WAL differs from input")
    if fresh is not None:
        if (data["engine"]["commit"] != fresh["engine"]["commit"] or
                data["compiler"]["commit"] != fresh["compiler"]["commit"] or
                fresh["store_sha256"] != {"ROW.WAL": store["wal_sha256"],
                                          "ROW.MANIFEST": store["manifest_sha256"]}):
            raise ValueError("session and fresh writers differ in revisions or committed bytes")
    lines = ["## Persistent Row writer", "",
             f"{count} single-key frames per session. The first reply includes startup and initialization.",
             "Warm latency covers one complete request and its durable acknowledgement. "
             "The frame rate includes the first request and excludes retries and client idle time.", "",
             "| Frames per group | First ms | Warm samples | Warm p50 / p95 / max ms | Retry p50 ms | Frames/s |",
             "| ---: | ---: | ---: | ---: | ---: | ---: |"]
    for group in groups:
        size = group["group_size"]
        requests = group["groups"]
        if group["store"] != store or len(requests) * size != count:
            raise ValueError("inconsistent session group count or committed store")
        for i, request in enumerate(requests):
            end = (i + 1) * size
            if (request["first_sequence"], request["last_sequence"], request["frame_count"],
                    request["payload_bytes"], request["new_ack_sequence"], request["retry_sequence"]) != (
                    end - size + 1, end, size, size * 80, end, end):
                raise ValueError("wrong session sequence or request size")
        times = [r["new_ack_ns"] for r in requests]
        retries = [r["retry_ns"] for r in requests]
        if any(type(n) is not int or n <= 0 for n in times + retries):
            raise ValueError("invalid session duration")
        warm = timing_stats(times[1:])
        retry = timing_stats(retries)
        rate = count * 1e9 / sum(times)
        if (group["first_ack_ns"] != times[0] or group["total_new_ack_ns"] != sum(times) or
                warm != group["warmed_ack_ns"] or retry != group["retry_ns"] or
                not math.isclose(rate, group["frames_per_second"])):
            raise ValueError("session statistics differ from raw samples")
        distribution = " / ".join(ms(warm[key]) for key in ("p50_ns", "p95_ns", "max_ns"))
        lines.append(f"| {size} | {ms(times[0])} | {warm['count']} | {distribution} | "
                     f"{ms(retry['p50_ns'])} | {rate:,.0f} |")
    lines.extend(["", "Every group was retried. All three group sizes produced identical WAL and manifest bytes."])
    return "\n".join(lines) + "\n"
