# SPDX-License-Identifier: Apache-2.0
"""Inventory successful Linux CI receipts and replay downloaded artifacts."""

import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re

import check_summary
import summary
import trials
import unit_report
from summary import load_json, require

PEERS = "4c2ab07d8df92d5a29aba873db8167ba6960bb0c"
CANDIDATE = "ebcd2340f1e16b7bc75ac06e21d9d0bd2b0a8a47"
TEST_FILES = """parallel-groups.json typed-projection.json typed-predicates.json cbj2-rates.json live-runs-overlap.json row-store/tcp.txt hybrid/checkpoint-recovery.txt hybrid/rotation.txt native.jsonl units.json checks.json mvp.json loader/column-session.txt row-store/automatic.txt
hybrid/recovery.txt query/stages.csv indexer/recovery.txt loader/recovery.txt
loader/ingest-recovery.txt row-store/recovery.txt row-store/schedule.json
row-store/session-recovery.txt vector/host.txt vector/disassembly.txt vector/samples.csv
rle/sizes.json rle/decode.csv dictionary/sizes.json bitpack/sizes.json codecs.csv density/trial.json
tail/lengths.json tail/conversions.csv""".split()
OPTIONS = ("databases", "kernel_trials", "append_matrix")


def metadata(kind):
    return dict(version=1, kind=kind, repository=os.environ["GITHUB_REPOSITORY"],
                event=os.environ["GITHUB_EVENT_NAME"], run_id=os.environ["GITHUB_RUN_ID"],
                attempt=os.environ["GITHUB_RUN_ATTEMPT"], engine=os.environ["ENGINE_REV"],
                compiler=os.environ["COMPILER_REV"], profile=os.environ.get("PROFILE", "chunk"),
                options=[key for key in OPTIONS if os.getenv(key.upper()) == "true"])


def required(meta):
    for key in ("engine", "compiler"):
        require(re.fullmatch("[0-9a-f]{40}", meta[key]), f"invalid {key}")
    for key in ("run_id", "attempt"):
        require(re.fullmatch("[1-9][0-9]*", meta[key]), f"invalid {key}")
    require(meta["version"] == 1 and meta["kind"] in ("tests", "benchmark"), "unknown proof")
    require(meta["repository"] == "CristianNichifor/crankbase" and
            meta["event"] in ("workflow_dispatch", "push", "pull_request", "schedule"), "unknown run")
    options = meta["options"]
    require(options == [key for key in OPTIONS if key in options], "invalid options")
    files = {"evidence.json"}
    if meta["kind"] == "tests":
        require(not options and meta["profile"] == "chunk", "invalid tests profile")
        return files.union(TEST_FILES)
    if meta["profile"] != "chunk":
        require(not options and meta["profile"] in ("full", "scale-sim"), "invalid generated profile")
        return files
    files.update(summary.CHUNK_FILES, ["resident.json", "service.json"])
    if "databases" in options:
        files.add("databases.json")
    if "kernel_trials" in options:
        files.add("trials/trials.json")
        files.update(f"peers-asm/{name}.asm" for name in summary.PEER_NAMES)
        for group, variants in (("baseline", trials.GENERATORS), ("candidate", trials.GENERATORS + trials.WIDE)):
            files.update(f"trials/{group}/{name}-{entry}.asm" for name in variants for entry in ("main", "timed"))
    return files


def inventory(root, files):
    result = {}
    for name in sorted(files):
        path = root / name
        require(path.resolve() == path.absolute() and path.is_file() and path.stat().st_size,
                f"missing, linked or empty file {name}")
        with path.open("rb") as stream:
            result[name] = dict(bytes=path.stat().st_size, sha256=hashlib.file_digest(stream, "sha256").hexdigest())
    return result


def check_units(data, meta):
    require(all(data[key] == meta[key] for key in ("engine", "compiler", "attempt", "run_id")),
            "discovery run mismatch")
    cases = data["cases"]
    counts = Counter(case["status"] for case in cases)
    counts["discovered"] = len(cases)
    require(data["scope"] == "python-unittest-discovery" and data["success"] is True and
            counts["passed"] and set(counts) <= {"passed", "skipped", "discovered"} and
            dict(counts) == data["counts"] and len({c["id"] for c in cases}) == len(cases)
            and not data["fixtures"], "incomplete discovery")
    for case in cases:
        if case["status"] == "skipped":
            require(case.get("details") and all(d["reason"] for d in case["details"]), "missing skip reason")


def replay(root, meta):
    engine, compiler = meta["engine"], meta["compiler"]
    tests = meta["kind"] == "tests"
    chunk = meta["profile"] == "chunk"
    scan = load_json(root / "evidence.json")
    require(scan["profile"] == meta["profile"], "unexpected scan profile")
    summary.validate_current(scan, engine, compiler, PEERS if chunk and not tests else None)

    def receipt(name):
        data = load_json(root / name)
        for key in ("engine", "compiler"):
            want = meta[key] if name == "widths.json" else dict(commit=meta[key], dirty=False)
            require(data[key] == want, f"{name} has unexpected {key}")
        return data

    if tests:
        units = load_json(root / "units.json")
        check_units(units, meta)
        native = unit_report.validate_native(units, root / "native.jsonl")
        report = load_json(root / "checks.json")
        recomputed = check_summary.inspect_checks(root, report["checks"], engine, compiler)
        require(recomputed["passed"] and report == recomputed, "check outcomes or traces disagree")
        summary.render_snapshot(receipt("mvp.json"), scan)
        import cbj2_rates
        import typed_predicates
        import typed_projection_scan
        import parallel_groups
        import density
        import live_runs_overlap
        overlap = live_runs_overlap.render(receipt("live-runs-overlap.json"))
        rates = cbj2_rates.render(receipt("cbj2-rates.json"))
        projection = typed_projection_scan.render(receipt("typed-projection.json"))
        predicates = typed_predicates.render(receipt("typed-predicates.json"))
        grouped = parallel_groups.render(receipt("parallel-groups.json"))
        blocks = density.render(load_json(root / "density/trial.json"))
        counts = units["counts"]
        return (f"### Python coverage after native builds\n\n"
                f"{counts['passed']} passed in discovery and {native} deferred methods passed with native binaries. "
                f"All {counts['discovered']} method IDs accounted for. Fault injections are counted separately.\n\n" + blocks + "\n\n" + overlap + "\n" + rates + "\n" + predicates + "\n" + projection + "\n" + grouped)
    if chunk:
        for name in (*summary.CHUNK_FILES, "resident.json"):
            receipt(name)
        mode = "matrix" if "append_matrix" in meta["options"] else "smoke"
        require(receipt("appends.json")["profile"] == mode, "wrong append matrix")
    sections = [summary.render_directory(root, ci=True)]
    if chunk:
        import service
        workload = receipt("service.json")
        resident = receipt("resident.json")
        for key in ("server", "loader", "hybrid"):
            require(workload["binary_sha256"][key] == resident["binary_sha256"][key],
                    f"{key} binary differs across trials")
        sections.append(service.render(workload, meta["profile"]))
    if "databases" in meta["options"]:
        import databases
        data = receipt("databases.json")
        require(data["profile"] == "chunk" and data.get("projection_io"), "missing database comparison")
        sections.append(databases.render(data))
    if "kernel_trials" in meta["options"]:
        data = load_json(root / "trials/trials.json")
        require(data["engine"] == dict(commit=engine, dirty=False), "wrong trial engine")
        sections.append("## Generated scan experiments\n\nCompare within each compiler. "
                        "Process medians and timed stage medians come from separate executions.")
        for group, ref in (("baseline", compiler), ("candidate", CANDIDATE)):
            require(data[group]["compiler"] == dict(commit=ref, dirty=False), "wrong trial compiler")
            trial = data[group]
            variants = trials.GENERATORS + (trials.WIDE if group == "candidate" else ())
            require(tuple(trial["builds"]) == variants and trial["rows"] == scan["rows"]
                    and trial["logical_bytes"] == scan["logical_bytes"], "wrong trial shape")
            for build in trial["builds"].values():
                for entry in ("main", "timed"):
                    summary.sha256(build[entry]["sha256"], entry)
                    summary.integer(build[entry]["bytes"], entry, 1)
            for batch in trial["rounds"]:
                for sample in batch:
                    for key in ("process_ns", "generation_ns", "scan_only_ns", "total_ns"):
                        summary.integer(sample[key], key, 1)
                    require(sample["generation_ns"] + sample["scan_only_ns"] <= sample["total_ns"],
                            "trial stages exceed total")
            sections.append(trials.report(trial))
    return "\n\n".join(sections) + "\n"


def process(root, kind=None, expected=None):
    root = root.resolve()
    path = root / "proof.json"
    meta = metadata(kind) if kind else load_json(path)
    for key, value in (expected or {}).items():
        require(meta[key] == value, f"unexpected {key}")
    files = required(meta)
    if not kind:
        actual = {str(p.relative_to(root)) for p in root.rglob("*") if p.is_file() or p.is_symlink()}
        require(actual == files | {"proof.json"} and not path.is_symlink(), "artifact file set differs")
    hashes = inventory(root, files)
    if not kind:
        require(meta["files"] == hashes, "receipt bytes or SHA-256 differ")
    report = replay(root, meta)
    if kind:
        path.write_text(json.dumps(dict(meta, files=hashes), indent=2) + "\n")
    url = f"https://github.com/{meta['repository']}/actions/runs/{meta['run_id']}/attempts/{meta['attempt']}"
    return (report + f"\n### Linux evidence · {meta['kind']}\n\n"
            f"[Run {meta['run_id']} · attempt {meta['attempt']}]({url}) · {len(files)} files with SHA-256 "
            "in `proof.json`. Check the final job outcome before citing this artifact.\n\n"
            "Shared-runner timings describe this workload and host. Generated logical bytes measure CPU work. "
            "They do not measure disk bandwidth, concurrent service capacity or a general database ranking.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True)
    seal = commands.add_parser("seal")
    seal.add_argument("--kind", choices=("benchmark", "tests"), required=True)
    verify = commands.add_parser("verify")
    verify.set_defaults(kind=None)
    keys = ("engine", "compiler", "run_id", "attempt", "profile")
    for key in keys:
        verify.add_argument("--" + key.replace("_", "-"))
    for command in (seal, verify):
        command.add_argument("directory", type=Path)
    args = parser.parse_args()
    try:
        print(process(args.directory, args.kind, {k: vars(args)[k] for k in keys if vars(args).get(k)}))
    except (ValueError, KeyError, TypeError, OSError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
