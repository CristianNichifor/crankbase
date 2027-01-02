# SPDX-License-Identifier: Apache-2.0
"""Linux server high-water marks and live storage snapshots for the bounded trial."""

from pathlib import Path
import stat
from time import perf_counter_ns

STREAMS = ("write", "verify_write", "verify_read", "analytical")


def peak_kib(pid):
    for line in Path(f"/proc/{pid}/status").read_text().splitlines():
        if line.startswith("VmHWM:"):
            _, value, unit = line.split()
            if unit == "kB" and int(value) > 0:
                return int(value)
    raise ValueError(f"missing VmHWM for {pid}")


def file_bytes(root):
    # Mutations may hard-link unchanged files into new parts and retire old parts.
    files = {}
    for path in root.rglob("*"):
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISREG(info.st_mode):
            files[info.st_dev, info.st_ino] = info.st_size
    return sum(files.values())


def active_bytes(engine, db):
    if engine == "postgres":
        sql = "SELECT pg_total_relation_size('data')"
    else:
        sql = ("SELECT sum(bytes_on_disk) FROM system.parts "
               "WHERE active AND database=currentDatabase() AND table='data'")
    [(size,)] = db.query(sql)
    return size


class Footprint:
    def __init__(self, engine, version):
        self.engine = engine
        self.values = dict(version=version, backend_peaks_kib={})
        self.start = perf_counter_ns()

    def empty(self, root, pid):
        self.root, self.pid = root, pid
        self.values["empty_bytes"] = file_bytes(root)

    def snapshot(self, stage, db=None):
        if stage == "before":
            self.values["initialization_ns"] = perf_counter_ns() - self.start
        else:
            self.values["server_peak_rss_kib"] = peak_kib(self.pid)
        size = file_bytes(self.root)
        self.values[stage + "_bytes"] = size
        self.values[f"active_{stage}_bytes"] = size if db is None else active_bytes(self.engine, db)


def throughput(summary):
    runtime = summary["elapsed_ns"]
    count = sum(summary[name]["count"] for name in STREAMS)
    return dict(runtime_ns=runtime, successful_ops=count, successful_ops_per_second=count * 1e9 / runtime)


def validate(record, summary):
    data = record["resources"]
    engine = record["engine"]
    version = record["revision"] if engine == "crankbase" else record["metadata"]["version"]
    if not isinstance(version, str) or not version.strip() or data["version"] != version:
        raise ValueError("resource version mismatch")
    for field in ("initialization_ns", "server_peak_rss_kib", "empty_bytes", "before_bytes",
                  "after_bytes", "active_before_bytes", "active_after_bytes"):
        if type(data[field]) is not int or data[field] < int(field != "empty_bytes"):
            raise ValueError(f"invalid {field}")
    for stage in ("before", "after"):
        active = data[f"active_{stage}_bytes"]
        total = data[stage + "_bytes"]
        if active > total or (engine == "crankbase" and active != total):
            raise ValueError("invalid active storage")
    peaks = data["backend_peaks_kib"]
    if (not isinstance(peaks, dict) or set(peaks) != (set(STREAMS) if engine == "postgres" else set())
            or any(type(n) is not int or n <= 0 for n in peaks.values())):
        raise ValueError("invalid backend peaks")
    for field, value in throughput(summary).items():
        if type(data[field]) is not type(value) or data[field] != value:
            raise ValueError(f"invalid {field}")
