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

## Experimental guarded transactions

The [transaction executable](../engine/row/transaction.crk) accepts a
single request on stdin in an isolated Row directory. Use only this
writer in that directory. It shares the Row frame and manifest format
but reserves part of the batch identifier for transaction metadata.
The default writer has no knowledge of that convention.

A read opens one manifest and checks its entire committed prefix. It
returns the values for 1–16 keys at one sequence, in request order. A
client can pass that sequence to subsequent reads and to a commit. All
versions remain addressable until the bounded store fills. The prototype
has no snapshot expiration, compaction, session or transaction spanning
multiple stores.

A commit carries 1–16 distinct changes. The single writer recovers the
committed state and checks the requested snapshot before staging any
changes. Choose one of two conflict rules.

| Mode | Admission rule |
| --- | --- |
| 1 · Snapshot | Reject the whole batch if any written key has a version newer than the snapshot. Deletion of an absent key and restoration of an old value both count as changes. Disjoint writers can commit from the same snapshot. |
| 2 · Strict | Require the snapshot to equal the current sequence. This protects read-dependent writes against intervening changes, including changes to keys outside the write set. It can also reject unrelated work. |

Snapshot mode allows write skew when decisions depend on different keys.
Use strict mode for every participant in a read-dependent invariant.
After a conflict, read again and recompute the transaction. The first
commit in a fresh directory starts at snapshot zero. After initialization
a read at zero returns misses.

The entire accepted batch occupies one Row WAL frame and advances the
sequence by one. The writer syncs the WAL, replaces the manifest and
syncs the directory before acknowledging. A reader racing publication
can see the new manifest before the writer receives its final sync
result. Resolve lost acknowledgements with an exact retry. As with the
original writer, stale writer markers require explicit operator recovery.

### Request and reply

Use little-endian u64 words. Start with magic `0x31544243` (CBT1) and
the mode. Finish with the existing FNV-1a checksum over every preceding
byte, including the mode. EOF terminates the request. This detects
accidental damage and provides no authentication.

- Mode zero takes a snapshot followed by the keys. Use the maximum u64
  to select the latest committed snapshot. Success prints the actual
  sequence, then a found flag and a value for each key. Missing keys
  return two zeros. Every number occupies one line.
- Modes one and two take a complete checksummed Row frame as the payload.
  Put a globally increasing client identity in the batch word and the
  requested snapshot plus one in the sequence word. Identities range
  from 1 through 2⁵⁴−1. On disk, the batch word becomes
  `identity × 1024 + snapshot + (512 if strict else 0)`. The sequence word
  holds the assigned commit sequence. The existing limit of 256 versions
  bounds the snapshot. A successful response prints the original commit
  sequence even for an exact retry after later commits.
- Exit 2 with empty stdout indicates a conflict, including an out-of-order
  identity or a changed retry. Exit 1 covers invalid input, capacity,
  lock and I/O errors. An I/O error can leave the outcome uncertain.

### Recovery checks

The [native fixture](../benchmarks/test_transactions.py) compares seeded
interleaved snapshot histories with a serial model and pauses a reader
after opening its manifest through two new publications. It injects
28 separate faults on the second transaction, checks all mutated keys
before retry and compares the recovered files to an uninterrupted run.
These cases run within a native method and are separate from the fixed
CI trace totals.

```bash
out=$(mktemp -d)
../crank-column/crank build engine/row/transaction.crk --target native --release \
  --memory-limit 1MiB -o "$out/transaction"
clang -std=gnu11 -O1 "$out/transaction/module.c" benchmarks/faults.c \
  -Wl,--wrap=write,--wrap=fsync,--wrap=renameat -lm -o "$out/transaction-faults"
python3 benchmarks/test_transactions.py "$out/transaction/program" "$out/transaction-faults"
```

## Explicit SQL transactions on the Row engine

The [pg_txn](../engine/transactions/pg_txn.crk) loopback fixture uses
the Row writer lock and durable batch publication. Use a dedicated store
and Simple Query. Each peer can BEGIN a snapshot, stage up to 16 changes
to distinct keys, read its staged values, COMMIT or ROLLBACK. Writes
require BEGIN. The fixed grant covers keys 0 through 127 and columns
c0, c1 and c2. A statement error puts the transaction in failed state.
Disconnect discards all staged changes and savepoints. Only a successful
COMMIT acknowledges durability.

### Row savepoints

A transaction can keep up to 16 named savepoints per peer. Each stores the
length of the append-only write set and a copy of the name in fixed
session storage. Names are case-insensitive ASCII identifiers matching
`[A-Za-z_][A-Za-z_0-9]{0,62}`. Longer names fail with `42622`. Quoted
names and multi-statement queries are unsupported. Send each line as
a separate Simple Query message.

```sql
BEGIN
INSERT INTO data (c0,c1,c2) VALUES (10,1,7)
SAVEPOINT before_extra
INSERT INTO data (c0,c1,c2) VALUES (11,1,8)
ROLLBACK TO before_extra
RELEASE SAVEPOINT before_extra
COMMIT
```

On an empty store this publishes only key 10. SAVEPOINT, RELEASE and
ROLLBACK TO never write the journal. Both RELEASE and ROLLBACK TO accept
an optional SAVEPOINT keyword before the name. The newest matching name
wins. Releasing it removes that mark and all younger marks, keeping their
writes. This exposes any older mark with the same name. Rolling back to a
mark discards later writes and younger marks, retains the target and
keeps the original BEGIN snapshot. Staged keys removed by rollback can
be written again.

The seventeenth mark fails with `54000`. An unknown mark fails with
`3B001`. In failed state, ROLLBACK TO a valid mark resumes the transaction
and returns ReadyForQuery status `T`. Full ROLLBACK or COMMIT in failed
state discards the entire transaction and returns a ROLLBACK tag.

Conflicting writes since the snapshot fail at commit. Disjoint write sets
can commit, so write skew remains possible. The [tests](../benchmarks/test_pg_txn.py)
include peer reuse and a partial WAL write under a Linux file size limit.
There is no cross-profile transaction coordinator, authentication or TLS.

## Offline change capture

The [changes reader](../engine/row/changes.crk) exports committed Row
frames in sequence order. Run it in the directory of one trusted Row
store after resolving any uncertain publication. Each invocation pins
one manifest and verifies **all** committed bytes through the same replay
as a point read. A corrupt later frame blocks even the first page. Bytes
after the committed end are ignored. The reader never changes the store.

A page contains up to 32 whole batches. Each Row transaction occupies
one frame, including all its tombstones. Treat the stored batch identifier
as opaque. Sequence numbers are contiguous even when identifiers skip.
An exact write retry produces no extra event. Grouping several independent
batches under one file sync does not turn them into one transaction.

All fields are little-endian u64. Checksums use the Row FNV-1a 64 function.

| Message | Fields in order |
| --- | --- |
| Request, 40 bytes then EOF | Magic 0x31444352 (RCD1), last consumed sequence, checksum through that sequence, batch limit 1–32, checksum of the first 32 bytes |
| Reply, 48 bytes then payload | Same magic, pinned head sequence, last returned sequence, checksum through that sequence, payload length in bytes, checksum of the first 40 bytes followed by the payload |
| Payload | Original consecutive Row frames strictly after the request cursor, up to 14,080 bytes |

1. Start at sequence zero with the checksum of empty input
   (0xcbf29ce484222325). Keep a separate cursor for each source store.
2. Require exit zero, exact framing, matching checksums and contiguous
   sequences before applying changes. A short write can leave partial
   output. Discard incomplete replies and retry the previous cursor.
3. Save the returned sequence and **cumulative** checksum atomically with
   the applied changes. Consumers without that atomicity must tolerate
   duplicate delivery. An empty page echoes the cursor. A returned
   sequence below the pinned head means more frames are available.
4. Exit 2 with no output indicates a cursor beyond the head or a different
   prefix. Stop and reconcile against a trusted snapshot. Exit 1 covers
   malformed requests, invalid stores and I/O errors.

A new invocation can observe a later append. The reader checks prefix
continuity, with no store UUID, authentication or protection against
deliberate edits. It inherits the 20,480-byte WAL and 256-version bounds.
This interface covers the Row WAL only. Hybrid replication, conflict
resolution, consumer retention and transport remain separate work.

The [fixture](../benchmarks/test_row_changes.py) pauses a reader during
transaction publication, consumes a full WAL and checks retries, gaps,
corruption and unpublished bytes.

```bash
out=$(mktemp -d)
for entry in transaction changes; do
  ../crank-column/crank build "engine/row/$entry.crk" --target native --release \
    --memory-limit 1MiB -o "$out/$entry"
done
python3 benchmarks/test_row_changes.py "$out/transaction/program" "$out/changes/program"
```

## Identity-bound Row change capture

The opt-in [stream CLI](../engine/row/stream.crk) adds RCD2 alongside
the unchanged RCD1 reader. It publishes one immutable `ROW.STREAM`
identity and can return a sorted snapshot and its resume cursor from one
pinned manifest. The same 20,480-byte WAL, 256 versions and 128 distinct
keys apply. Every request replays the entire committed prefix. There is
no history truncation, network transport or automatic conflict resolution.

1. Choose a unique nonzero 16-byte ID per independent store and keep it
   separately from the store. Run enrollment against an initialized Row
   store. The writer marker excludes other writers. The CLI syncs the
   directory, verifies the committed WAL, replaces the identity file
   and syncs the directory again. If interrupted, establish that the
   writer is dead before clearing its marker. Retry enrollment with the
   same ID until success before admitting consumers.
2. Enrollment and snapshot reads return all live key/value pairs in
   ascending key order. Both return a cursor at the pinned head. A retry
   can see a later head. Install a replacement snapshot and its cursor
   atomically. Use a fresh bootstrap only after an explicit decision to
   replace local state.
3. Resume from that cursor. Each page contains up to 32 complete
   transactions, including deletes. Validate the entire reply against
   the **current** cursor before applying it. Persist the returned cursor
   with the changes. An empty page means the consumer caught up through
   the observed head. Previous valid requests remain replayable.
4. Every request checks the ID and the enrollment prefix. Resume also
   checks both the consumed prefix and the greatest observed head, even
   if a page ended earlier. A changed or shortened previously observed
   WAL requires reconciliation. Never silently enroll a missing identity
   on a snapshot or resume failure.

Use the [Python codec](../clients/row_stream.py) with a trusted binary and
store directory. This example starts a consumer against an enrolled store.
The caller supplies `program`, `folder` and the trusted `stream_id`.

```python
import subprocess
from clients import row_stream

def read(cursor=None):
    data = row_stream.request(stream_id, cursor)
    run = subprocess.run([program], cwd=folder, input=data, capture_output=True,
                         check=True, timeout=10)
    return row_stream.accept(stream_id, run.stdout, cursor)

cursor, rows = read()
# Install rows and cursor together before continuing.
next_cursor, transactions = read(cursor)
```

For enrollment pass `enroll=True` to both codec functions with no cursor.
A change is a triple of key, value and delete flag. On delete the value is
zero. A live zero value remains distinct. No partial reply can be used.
The codec checks framing, the echoed request, checksums, order and batch
boundaries before returning. It does not implement a durable consumer.

### Experimental RCD2 layout

All numeric fields are little-endian u64. The ID is opaque. Each checksum
uses the Row FNV-1a 64 function. A prefix checksum covers original WAL
bytes through a whole transaction, starting from the empty-input seed.

| Record | Fields in order |
| --- | --- |
| ROW.STREAM, 48 bytes | Magic 0x32495352, ID, enrollment sequence, enrollment prefix checksum, checksum of the first 40 bytes |
| Request, 80 bytes then EOF | Magic 0x32444352, mode, ID, consumed sequence and prefix checksum, observed sequence and prefix checksum, batch limit, checksum of the first 72 bytes |
| Response, 120 bytes then payload | First 72 request bytes, current head sequence and prefix checksum, returned sequence and prefix checksum, payload byte length, checksum of the first 112 bytes followed by payload |

Modes 0 (enroll and snapshot) and 1 (snapshot) require all five fields
between the ID and checksum to be zero. Their payload is at most 2,048
bytes of key/value pairs. Mode 2 (resume) requires a limit of 1–32.
Its payload contains original Row frames strictly after the consumed
sequence. On every successful reply the returned sequence becomes the
next consumed sequence and the pinned head becomes the next observed
sequence. Save both checksums with those sequences and the ID.

Exit 2 signals an identity mismatch, cursor gap or changed prefix. Exit 1
covers malformed requests, invalid stores, busy enrollment and I/O errors.
These are continuity checks for trusted local files. Checksums and IDs
provide no authentication. Copies that share the same identity and
history are indistinguishable. Give an independent fork a new identity
before serving it. Track committed backups together with their stream
identity. A valid older cursor can be replayed if a consumer loses its
own state.

The [native fixture](../benchmarks/test_row_stream.py) checks enrollment
under 20 injected scheduling, short-write and I/O faults, snapshot handoff
across a real commit, retry, the full WAL and malformed or reordered
requests and responses. CI builds the native CLI with a 1 MiB heap limit.
