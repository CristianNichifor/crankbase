# SPDX-License-Identifier: Apache-2.0
"""Check worker eligibility and exact native PAX results against the row model."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile

from oracle import VALID_ROWS, expected


SOURCE = Path(__file__).resolve().parents[1] / "engine/column/parallel_tool.crk"


def check(compiler):
    report = subprocess.check_output([compiler, "effects", SOURCE], timeout=60)
    tasks = json.loads(report)["tasks"]
    if len(tasks) != 4 or any(t["runs"] != "pool" or len(t["beside"]) != 3 for t in tasks):
        raise SystemExit(f"expected four pool-eligible scans, got {tasks!r}")
    with tempfile.TemporaryDirectory() as work:
        for threads in (1, 4):
            out = Path(work) / str(threads)
            subprocess.run(
                [compiler, "build", SOURCE, "--target", "native", "--threads", str(threads),
                 "--release", "-o", out],
                check=True, timeout=120,
            )
            for rows in VALID_ROWS:
                result = subprocess.check_output(
                    [out / "program"], input=f"{rows}\n".encode(), timeout=30,
                )
                if result != expected(rows):
                    raise SystemExit(f"{threads=} {rows=} returned {result!r}")
            print(f"PASS PAX reduction with --threads {threads} for rows {VALID_ROWS}")


if __name__ == "__main__":
    check(sys.argv[1])
