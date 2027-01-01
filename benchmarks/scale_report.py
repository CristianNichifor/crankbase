# SPDX-License-Identifier: Apache-2.0
"""Validate a complete indexed SQL scale sweep before rendering CI evidence."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path

import htap_scale as scale
from realistic_sparse import unique_object


def render(record, engine, compiler):
    for key, expected in (("revision", engine), ("compiler_sha", compiler),
                          ("run_id", os.environ["GITHUB_RUN_ID"]),
                          ("run_attempt", os.environ["GITHUB_RUN_ATTEMPT"]),
                          ("clients", list(scale.CLIENTS)), ("profile", "hosted")):
        if record[key] != expected:
            raise ValueError(f"unexpected {key}")
    stats = scale.replay(record)
    lines = ["## Indexed SQL · 4,096 keys", "",
             "Matched writer schedules on separate stores. The mixed trial reserves one "
             "session for visibility checks after every acknowledgement from writer zero. "
             "Analytical sessions run grouped SUM. All times are milliseconds.", "",
             "| Sessions | Writers | Mode | Writes/s | p50 | p95 | p99 | p99.9 | Max | Dispatch p99 | Read p99 |",
             "|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for clients in scale.CLIENTS:
        for mode, trial in stats[str(clients)].items():
            write = trial["write"]
            timers = write["scheduled_to_reply"]
            cells = [f"{timers[k+'_ns']/1e6:.3f}" for k in ("p50", "p95", "p99", "p999", "max")]
            mixed = mode == "mixed"
            read = f"{trial['analytical']['scheduled_to_reply']['p99_ns']/1e6:.3f}" if mixed else "—"
            lines.append(f"| {clients if mixed else clients//2} | {clients//2} | {mode} | "
                         f"{trial['writes_per_second']:.1f} | " + " | ".join(cells) +
                         f" | {write['send_to_reply']['p99_ns']/1e6:.3f} | {read} |")
    lines += ["", "Scheduled times include driver backlog. Dispatch starts at client adapter entry. "
              "At fewer than 1,000 samples p99.9 equals the maximum. The Python driver "
              "shares one logical CPU. The server serializes statements, including sync. "
              "This fixture has no background export or transaction pooling.", "",
              f"CPU placement · {scale.latency.describe_placement(record['affinity'])}"]
    return "\n".join(lines)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--receipt", required=True, type=Path)
    parser.add_argument("--compiler", required=True)
    parser.add_argument("--engine", required=True)
    args = parser.parse_args()
    raw = args.receipt.read_bytes()
    print(render(json.loads(raw, object_pairs_hook=unique_object), args.engine, args.compiler))
    print(f"\nReceipt SHA-256 `{sha256(raw).hexdigest()}`")
