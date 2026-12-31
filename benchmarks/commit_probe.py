# SPDX-License-Identifier: Apache-2.0
"""Build a timed copy of the versioned TCP writer, leaving release sources untouched."""

from pathlib import Path
import shutil
import subprocess
import sys

from trials import ROOT, replace_once


# One record per new row, in WAL order. Retries, rejected requests and
# initialization produce no records. Drain only after the socket loop stops.
TRACE = """
pub type Trace {
    clock: time.Clock
    ready: [GROUP]time.Instant
    staged: [GROUP]time.Instant
    hashed: time.Instant
    replacing: time.Instant
    replaced: time.Instant
    writing: time.Instant
    syncing: time.Instant
    synced: time.Instant
}

pub fn trace_start(clock: time.Clock) -> Trace {
    let now = time.now(clock)
    return Trace {
        clock, ready: [GROUP]time.Instant { repeat now },
        staged: [GROUP]time.Instant { repeat now },
        hashed: now, replacing: now, replaced: now,
        writing: now, syncing: now, synced: now,
    }
}
"""

RECORD = """
    let finished = time.now(trace.clock)
    for i in before.rows..state.rows {
        let ready = trace.ready[i - before.rows]
        let offset = i * 11
        samples[offset] = (i + 1) as i64
        samples[offset + 1] = state.rows as i64
        samples[offset + 2] = time.as_nanos(began - ready)
        samples[offset + 3] = time.as_nanos(trace.writing - began)
        samples[offset + 4] = time.as_nanos(trace.syncing - trace.writing)
        samples[offset + 5] = time.as_nanos(trace.synced - trace.syncing)
        samples[offset + 6] = time.as_nanos(finished - trace.synced)
        samples[offset + 7] = time.as_nanos(finished - ready)
        samples[offset + 8] = time.as_nanos(trace.staged[i - before.rows] - ready)
        samples[offset + 9] = time.as_nanos(trace.hashed - began)
        samples[offset + 10] = time.as_nanos(trace.replaced - trace.replacing)
    }
"""


def instrument(src):
    """Refuse to build when a timing boundary no longer matches exactly once."""
    versions = src / "versions.crk"
    updates = src / "cvm1_updates.crk"
    replace_once(versions, "pub type Versions {", TRACE + "\npub type Versions {")
    for marker in ("fn prepare(file: mut host.FileAccess, end: usize, data: []u8",
                   "fn extend(folder: ref host.DirectoryAccess, end: usize, data: []u8",
                   "pub fn reopen(folder: ref host.DirectoryAccess, latest: mut []u8",
                   "prepare(mut file, end, data",
                   'extend(ref folder, 0, ""',
                   "extend(ref folder, before.rows * FRAME, data"):
        extra = "trace: mut Trace" if "fn " in marker else "mut trace"
        replace_once(versions, marker + ")", marker + ", " + extra + ")")
    replace_once(versions, "fn publish(folder: ref host.DirectoryAccess, head: Commit)",
                 "fn publish(folder: ref host.DirectoryAccess, head: Commit, trace: mut Trace)")
    for head in ("empty", "next"):
        replace_once(versions, f"publish(ref folder, {head})", f"publish(ref folder, {head}, mut trace)")
    replace_once(versions, "    try extend(ref folder, before.rows",
                 "    trace.hashed = time.now(trace.clock)\n    try extend(ref folder, before.rows")
    replace_once(versions, "    try dir.replace_file(ref folder, ref name, data)", """
    trace.replacing = time.now(trace.clock)
    try dir.replace_file(ref folder, ref name, data)
    trace.replaced = time.now(trace.clock)""")
    write = "if data.len != 0 { try fs.write(mut file, data) }"
    sync = "try fs.sync(mut file)"
    replace_once(versions, write + "\n    " + sync,
                 "trace.writing = time.now(trace.clock)\n    " + write +
                 "\n    trace.syncing = time.now(trace.clock)\n    " + sync +
                 "\n    trace.synced = time.now(trace.clock)")
    replace_once(versions, "group: []u8) -> VersionError!void {\n    let before = state.committed",
                 "group: []u8, trace: mut Trace, samples: mut []i64) -> VersionError!void {\n"
                 "    let before = state.committed")
    replace_once(versions, "    let size = (state.rows - before.rows) * FRAME",
                 "    let began = time.now(trace.clock)\n    let size = (state.rows - before.rows) * FRAME")
    replace_once(versions, "    state.committed = next", RECORD + "    state.committed = next")

    replace_once(updates, "import versions.{KEYS", "import versions.{Trace, trace_start, KEYS")
    replace_once(updates, "type Updates {", """type Updates {
    trace: Trace
    samples: Buffer(i64)
    pending: usize""")
    # Capture just before staging. Only advance the sample cursor if the
    # request created a new version, even when two peers share a retry.
    replace_once(updates, "        let sequence = stage_update(", """        let ready = time.now(self.trace.clock)
        let prior = self.state.rows
        let sequence = stage_update(""")
    replace_once(updates, "        if sequence == (LIMIT", """        if self.state.rows > prior {
            self.trace.staged[self.pending] = time.now(self.trace.clock)
            self.trace.ready[self.pending] = ready
            self.pending += 1
        }
        if sequence == (LIMIT""")
    replace_once(updates, "publish_updates(ref folder, mut self.state, self.group)",
                 "publish_updates(ref folder, mut self.state, self.group, mut self.trace, mut self.samples)")
    replace_once(updates, "        return self.state.rows as u64", """        self.pending = 0
        return self.state.rows as u64""")
    replace_once(updates, "    let state = try reopen(ref folder, mut latest)", """    mut trace = trace_start(clock)
    let samples = try buffer.fill(mut heap, LIMIT * 11, 0 as i64)
    let state = try reopen(ref folder, mut latest, mut trace)
    let initial = state.rows""")
    replace_once(updates, "Updates { state,", "Updates { trace, samples: move samples, pending: 0, state,")
    run = "    try run(Updates, N, mut writer, mut door, clock, ref folder)"
    replace_once(updates, run, run + """
    for i in (initial * 11)..(writer.state.rows * 11) { print(writer.samples[i]) }""")


def build(compiler: Path, work: Path) -> Path:
    src = work / "probe-src"
    src.mkdir()
    for path in (ROOT / "engine/hybrid").glob("*.crk"):
        shutil.copyfile(path, src / path.name)
    instrument(src)
    out = work / "probe"
    subprocess.run([sys.executable, compiler / "crank", "build", src / "cvm1_updates.crk",
                    "--target", "native", "--release", "--memory-limit", "8MiB", "-o", out],
                   check=True, stdout=sys.stderr, timeout=180)
    return out / "program"
