# Row replay kernel

The [replay executable](../engine/row/main.crk) answers a point query
over a caller-supplied range of committed frames. Separate file-backed
writer and reader programs exercise publication and recovery. Checkpoints remain a separate gate. The format is experimental.

## Bounded state

Each batch contains 1–16 distinct unsigned 64-bit keys. An update carries
a u64 value. A deletion carries zero and appends a tombstone even if the
key was absent. All changes in a batch share one sequence. Sequences
start at 1 and advance without gaps. Batch identifiers are nonzero and
strictly increasing, with gaps allowed.

A sorted primary index maps at most 128 distinct keys to their newest
versions. A fixed array holds at most 256 versions, including deletions.
Reject an operation that would exceed either capacity before changing
state. Each version links to the previous version of that key. Lookups
at sequence S skip newer versions. A visible deletion ends the search.
Snapshot zero is empty. A future sequence is an error. Replaying into
private state keeps a later corrupt frame from exposing earlier results.

## Request and reply

All input words are little-endian u64. The request starts with key,
snapshot sequence and committed byte length. Exactly that many frame
bytes must follow, then EOF. The maximum length is 20,480 bytes for
256 single-change batches. The reader needs one frame of at most 440
bytes at a time.

| Word | Meaning |
| --- | --- |
| 0 | Magic 0x31574243 |
| 1 | Version 1 |
| 2 | Total frame bytes including checksum, 56 + 24 × count |
| 3 | Batch identifier |
| 4 | Sequence |
| 5 | Change count |
| 6 onward | One triple of key, value and delete flag (0 or 1) per change |
| Last | FNV-1a 64 over all earlier bytes of this frame |

The checksum detects accidental damage. It provides no authentication.
A successful request prints four decimal lines ending in LF. They give
the final sequence, total version count, found flag and value. A miss
prints zero for both flag and value. A present zero prints flag one.
Any invalid request exits with status 1 and empty stdout.

## Run locally

Use the [pinned compiler setup](column.md#reproduce-the-check).

```bash
out=$(mktemp -d)
../crank-column/crank build engine/row/main.crk --target native --release --memory-limit 1MiB -o "$out"
python3 benchmarks/test_row.py "$out/program"
```

The heap limit excludes stack and executable memory. The primary index,
version array, batch and frame scratch are bounded independently.
The [reference model](../benchmarks/test_row.py) builds requests in Python
and checks the complete process reply.

## File-backed writer and reader

Run each program in a dedicated local directory. Use a filesystem that
supports exclusive creation, atomic replacement of a regular file and
directory sync. All participants must respect the single-writer marker.
No external process may edit the log or replace a committed file.

```bash
set -euo pipefail
out=$(mktemp -d)
for entry in reader writer; do
  ../crank-column/crank build "engine/row/$entry.crk" --target native --release --memory-limit 1MiB -o "$out/$entry"
done
python3 benchmarks/test_row_store.py "$out/writer/program" "$out/reader/program"
```

The [writer](../engine/row/writer.crk) takes one complete frame on stdin.
On success it prints the current sequence followed by LF. A byte-identical
retry of any committed frame returns the current sequence without appending.
A changed retry or out-of-order frame fails. The [reader](../engine/row/reader.crk)
takes exactly two little-endian u64 words, key and snapshot. Its reply
matches the replay executable. Neither program writes a partial query
result on a validation error. An interrupted or missing acknowledgement
requires retrying the exact original frame.

1. Acquire `ROW.WRITER` exclusively and sync the directory. This sync also
   resolves a previous uncertain manifest rename before a retry succeeds.
2. On first use, sync the empty `ROW.WAL` and its name. Publish a manifest
   for the empty generation. A missing manifest beside a nonempty log
   is an error. A manifest always requires an existing log.
3. Validate the manifest and replay the entire committed prefix into
   private state. Verify order, bounds, frame checksums and the complete
   prefix checksum. Check capacity and stage the new index before writing.
4. Discard any unpublished suffix, append the complete frame, sync and
   close the log. Replace `ROW.MANIFEST` through a synced temporary file
   and sync the directory before returning the new sequence. An error
   after rename may leave the new generation visible. Reopen to resolve it.

The [manifest](../engine/row/manifest.crk) has six little-endian u64 words.
They hold magic 0x314d4252, version 1, committed byte length, sequence,
FNV-1a 64 of the committed prefix, then FNV-1a 64 of the first 40 bytes.
Readers keep their opened manifest and use only that immutable prefix.
An append can replace the name while an earlier reader is running.

A killed writer or a failed cleanup can strand the marker. Never
automatically delete a marker. Tests remove it only after the child has
terminated in their own disposable directory. Interrupted replacements
can leave temporary files. Cleanup and total disk usage need operational
limits before long-lived deployments.

## Recovery evidence and limits

The [fault sweep](../benchmarks/test_row_crashes.py) wraps file writes,
syncs and renames in a test build. It exercises errors, short writes,
torn writes and process termination around publication. Each case
reopens twice and retries the original frame. The first commit includes
empty initialization. The next commit starts with acknowledged data.
A [separate test](../benchmarks/test_row_store.py) pauses a reader after
opening the manifest, publishes a deletion and verifies both snapshots.
The [seeded schedule](../benchmarks/test_row_schedule.py) runs 33 batches
with logical ticks, historical queries and uncertain replies. The
[allocation test](../benchmarks/test_row_oom.py) repeats append, retry
and lookup under a 16 KiB heap cap and checks the published files.
The hosted workflow retains the trace and seeded schedule. These tests
do not establish device behavior on power loss.

Each invocation rebuilds the index from at most 20,480 committed bytes.
The writer and file reader each reserve a log buffer of that size in
addition to the fixed index, versions and scratch. They refuse a batch
that exceeds capacity. No background reclamation runs.

A future checkpoint must publish a fresh log and immutable checkpoint
together. Define the oldest supported snapshot and the retry retention
window before removing any history. Retain the exact batch bytes needed
to resolve supported retries. Reclaim old generations only after their
readers finish. Checkpoint failure must preserve every acknowledged batch.

## Latency receipt

Run `python3 benchmarks/row.py --compiler ../crank-column --profile sample`
on Linux for 128 single-key commits drawn from 16 keys. Use `smoke` for
eight commits without percentiles. The driver starts a new process per
operation and checks each acknowledgement and query against the model.
It verifies the final WAL byte for byte. The receipt includes toolchain,
host, build and store hashes, raw nanoseconds and nearest-rank p50, p95
and p99 for each operation in the sample profile.

A write includes process startup, replay of prior history, syncs and exit.
The first write includes initialization. A fresh reader rebuilds the index
after each write. An exact retry follows that read with a warm filesystem
cache. Keep these observations separate from in-process index latency.

## Persistent single-writer sessions

[session.crk](../engine/row/session.crk) accepts a stream of caller-grouped
commits. A single client owns stdin and stdout. It chooses the group
boundary before sending a request. There is no network listener, timer
or queue that combines independent clients.

Each request starts with a little-endian u64 payload length in bytes
(80 through 7,040), followed by one through sixteen complete frames
in the existing format. Send the next request after reading the reply.
A successful group returns one little-endian u64 giving the highest
committed sequence. The writer flushes this reply while stdin is open.
EOF between requests exits successfully. A partial length or payload,
invalid group, conflicting retry or I/O error terminates the process
with status 1. Treat any missing or incomplete reply as uncertain.
Resolve the writer marker as described above before restarting.

The first complete request acquires the exclusive writer marker. The
session syncs the directory and recovers the published WAL prefix once.
It keeps the 20,480-byte log cache, the existing fixed index and a
7,040-byte request buffer for the session. The version and key limits
still apply. Long-lived sessions have no automatic checkpoint or eviction.

A group has two possible meanings.

- **New frames** must start at the next sequence. All sequences must be
  contiguous and batch IDs strictly increasing. The session validates
  every change in private state before touching the log. It appends and
  syncs the entire group, replaces the manifest once, then syncs the
  directory before replying. The published sequence advances by the
  number of frames. Historical reads can still address individual
  frame sequences after publication.
- **Retries** must match a contiguous range of whole committed frames
  byte for byte. They return the current high sequence without publishing.
  A group mixing old and new frames is rejected. Group boundaries are
  absent from the log, so a client can also retry one committed frame.

An error discards all private state by terminating the session. The
single-frame writer and the session use [the same publication path](../engine/row/publication.crk).
Both extend the checksum of a verified prefix. No disk format change
is required. Readers still reopen and validate each pinned snapshot.

### Checks and measurements

```sh
python3 benchmarks/session.py --compiler ../crank-column --profile smoke
```

The hosted sample reuses the 128 single-key frames from the fresh-process
benchmark in separate sessions with 1, 4 and 16 frames per group. It
compares final WAL and manifest hashes across all writers. Each request
gets one exact retry, followed at session end by 22 independent reader
checks. The first acknowledgement includes startup and initialization.
The remaining 127, 31 and 7 new acknowledgements respectively provide
the warm samples. Rates divide frames by cumulative new-request time.
They exclude retries, idle time and any time spent assembling a group.
A group p95 based on seven observations is the maximum. These samples
do not establish sustained throughput or queueing latency.

The [session fault sweep](../benchmarks/test_session_crashes.py)
interrupts the second group after the first reply. Equal frame lengths
put a torn WAL write exactly at a frame boundary. Only the prior or
complete next group may be visible on restart. A fresh retry must leave
one copy of each frame. The sweep simulates system call failures and
process termination. Storage-device power loss remains untested.

### Hosted acknowledgement sample

[Run 52999280929](https://github.com/CristianNichifor/crankbase/actions/runs/52999280929)
used CrankBase `b64397b`, Crank `6057e13` and an Intel Xeon 6975P-C.
The [fresh writer](evidence/row-b64397b/latency.json) took 0.982 ms
at p50 and 1.097 ms at p95 across 128 writes including process start
and exit. The [sessions](evidence/row-b64397b/session.json) committed
identical bytes. Each row below covers 128 frames in one process.

| Frames per request | First ack ms | Warm samples | Warm p50 ms | Warm p95 ms | Frames per second of new-request time |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 2.199 | 127 | 0.326 | 0.348 | 2,927 |
| 4 | 1.262 | 31 | 0.337 | 0.425 | 10,454 |
| 16 | 1.235 | 7 | 0.324 | 0.415 | 34,921 |

The [fault log](evidence/row-b64397b/session-recovery.txt) records
25 interruptions of the second group. These key/value frames exercise
the bounded writer. A 1,500-column tail needs a separate representation.

## Automatic group commit

[automatic.crk](../engine/row/automatic.crk) accepts one frame per request.
Send its byte length as a little-endian u64 followed by the complete 80–440
byte frame. A single stream may pipeline requests. Each gets one u64 reply
in order containing the highest durable sequence in its group. For example,
three fresh requests committed together at sequences 4, 5 and 6 each return
6. An exact retry returns the current durable sequence.

The writer reads up to 7,168 bytes at a time. Once the first request is
complete it collects up to 16 complete fresh requests already buffered,
with at most 7,040 payload bytes. A retry or partial next packet ends the
group. A lone complete request can commit immediately. Read boundaries
affect group sizes, so callers must not depend on a specific grouping.
Use the explicit session when several frames must form one atomic request.

The [shared writer](../engine/row/groups.crk) stages the whole group,
syncs the WAL and publishes the manifest before replying. Invalid input
can reject a pending group and ends the session. If a reply is lost,
retry unacknowledged frames in order with the same bytes. This mode has
one input stream, no collection timer and no cross-connection scheduler.
The existing fixed limits on keys, versions and WAL length still apply.
