# SPDX-License-Identifier: Apache-2.0
"""Count guest instructions for the same append and retry with two native loaders."""

import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile

from test_loader import request


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def trial(loader, folder, trace, width, rows):
    prior = request(1, [tuple((17 * i + 31 * c + 7) % 1024 for c in range(width))
                        for i in range(rows)])
    extra = request(2, [tuple(range(width))])
    counts = {}
    files = None
    for stage in ("prepare", "append", "retry"):
        prepare = stage == "prepare"
        command = [] if prepare else ["valgrind", "--tool=cachegrind", "--quiet",
                                      f"--cachegrind-out-file={trace}"]
        result = subprocess.run([*command, loader], cwd=folder, input=prior if prepare else extra,
                                capture_output=True, timeout=180, check=True)
        if result.stdout != (b"1\n" if prepare else b"2\n"):
            raise ValueError(f"unexpected {stage} reply")
        if prepare:
            continue
        lines = trace.read_text().splitlines()
        if not any(line.split() == ["events:", "Ir"] for line in lines):
            raise ValueError("expected instruction-only Cachegrind")
        counts[stage] = int(next(line.split()[1] for line in lines if line.startswith("summary:")))
        trace.unlink()
        current = {p.name: digest(p) for p in sorted(folder.iterdir())}
        if files is not None and current != files:
            raise ValueError("retry changed the snapshot")
        files = current
    return {"instructions": counts, "files": files}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("candidate", type=Path)
    args = parser.parse_args()
    binaries = {key: path.resolve() for key, path in vars(args).items()}
    report = {"valgrind": subprocess.check_output(["valgrind", "--version"], text=True).strip(),
              "sha256": {k: digest(v) for k, v in binaries.items()}, "cases": []}
    with tempfile.TemporaryDirectory() as work:
        for width, rows in ((2, 4096), (1500, 256)):
            results = {}
            for key, binary in binaries.items():
                with tempfile.TemporaryDirectory(dir=work) as store:
                    results[key] = trial(binary, Path(store), Path(work) / "trace", width, rows)
            if results["baseline"]["files"] != results["candidate"]["files"]:
                raise ValueError("snapshot disagreement")
            report["cases"].append({"width": width, "prior_rows": rows, **results})
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
