# Experimental Column snapshots

The [reader](../engine/column/reader.crk) takes the working directory as
a read-only capability. It reads a two-byte little-endian projection from
stdin followed by EOF. Use 65535 for the seven-field checksum or a column
index for the [six-field selected sum](column.md#prebuilt-page-runner).
It returns status 1 with empty stdout on an invalid request or snapshot.
Each invocation pins one manifest. It never writes, repairs or removes files.

## Layout under test

All numbers below are little-endian u64 words. This is a private experimental
format with no compatibility guarantee. The common prefix contains the magic
word, version 1, table 1, schema 1, layout 1, required features 0 and the
column count from 1 through 1,500. Only plain PAX is accepted.

| File | After the seven-word prefix | Bound |
| --- | --- | --- |
| `MANIFEST`, magic `0x314d4243` | Generation N, N descriptors, then a checksum of the preceding words | 1–256 descriptors, at most 8,264 bytes |
| Segment, magic `0x31534243` | Batch ID, segment ID, row count, then whole PAX pages | 1–65,536 rows, at most 256 pages |

Each descriptor gives batch ID, segment ID, row count and segment checksum.
IDs are nonzero and unique within their respective namespaces. A segment
name is `s` followed by the segment ID as exactly sixteen lowercase hex digits.
Names and page offsets are derived from validated dimensions. No path strings
or offsets are accepted from the manifest.

Each segment starts a new physical page. A page has width × 256 cells.
Unused lanes must be zero. The segment checksum covers the header, payload
and padding. Start each checksum at 14695981039346656037. For every word,
XOR it into the state then multiply by 1099511628211 modulo 2^64. This is
a check for accidental damage only. It cannot authenticate a store.

## Reader invariants

The reader validates the bounded manifest before opening segments. It
derives the exact segment length and checks its header against the descriptor.
It decodes one page at a time, keeping query state private until the last
checksum and EOF pass. Logical chunks span segments. The reported page count
includes separate segment tails. Selected-only projections still validate
all payload bytes, including columns the query skips. Unreferenced files
are ignored. Writers must preserve published files while readers use them.

On Linux with the [pinned compiler](column.md#reproduce-the-check), run
the fixture and rejection corpus in hosted CI with the following commands.

```sh
out=$(mktemp -d)
../crank-column/crank build engine/column/reader.crk --target native --release --memory-limit 4MiB -o "$out/reader"
python3 benchmarks/test_store.py "$out/reader/program"
```

[The independent fixture builder](../benchmarks/test_store.py) writes
temporary stores and opens a fresh reader for every query. It is test
tooling and makes no durability guarantee.

## Bulk append

The [loader](../engine/column/loader.crk) owns the write capability for a
dedicated local directory. Its 20-byte stdin header contains ASCII `CBL1` or `CBI1`,
width (u16), zero flags (u16), row count (u32) and nonzero batch ID (u64).
Follow it with exactly rows × width u64 cells in row-major order and EOF.
All integers are little-endian. The first batch fixes the width. Append one
batch of up to 65,536 rows per process. Each batch adds one immutable segment.

On success stdout contains the current generation as decimal plus LF. A
retry of an existing ID must reproduce the exact original bytes, including
the row count. The loader compares bytes even when checksums match.
A failed or lost acknowledgement can follow publication. Stop and reopen
the store, then retry with the same ID and input. Never assume a failure
means the old generation is still current.

1. Acquire the exclusive `WRITER` marker. Require directory sync support.
   Validate the existing snapshot, including every referenced segment.
   The cost of this conservative check grows with the store.
2. Claim a fresh name with exclusive creation. Skip existing names among
   candidates 1 through 512. Refuse when no name is available. The loader
   uses two page buffers (6,144,000 bytes at full width) and bounded scratch.
   Transpose each page and write zeroes to all unused lanes.
3. Sync and close the segment and sync the directory. Replace the manifest
   with `dir.replace_file`, which syncs its temporary file before renaming.
   Require a final directory sync before acknowledging. Never delete an
   earlier published segment. An interrupted attempt can leave an orphan.
4. Release the marker on normal exit. After a kill or restart, the marker
   may remain. An operator must establish that no writer can still be active
   before removing it. Readers do not require the marker.

Assume exclusive control of the store, cooperating writers, atomic same-directory
rename and a Linux filesystem and device that honor file and directory sync.
The [test-only linker harness](../benchmarks/faults.c) injects short writes,
torn writes, failed operations and process kills around writes, syncs and rename.
[Recovery checks](../benchmarks/test_crashes.py) reopen twice, retry and reopen
again. A separate [heap limit test](../benchmarks/check_oom.py) checks that a
failed wide append preserves the preceding snapshot. These tests do not simulate
power loss or establish durability on other filesystems.

**Operational limits.** A missing manifest is treated as an uninitialized
store so an interrupted first publication can be retried. Never run the
loader against a previously published directory whose manifest has gone
missing. Investigate the damage before any writes. A failed unlink of the
writer marker can also leave it behind after a successful publication.
The same exclusive recovery procedure applies.

## Index during ingestion

Use `CBI1` for every batch to make the snapshot ready for selective
reads at publication. The remaining fields and payload are identical
to `CBL1`. The loader computes a running CRC per column over the encoded
bytes, including padding. After syncing and closing the new segment,
it atomically replaces and syncs its index before publishing the manifest.
A crash before the manifest rename can leave an unreferenced segment
and index. Readers use only the segments named by the manifest.
The [two-rename recovery sweep](../benchmarks/test_ingest_crashes.py)
checks both readers before and after retry.

The index covers just this batch. The loader still validates all prior
segments on append. A `CBI1` retry compares the complete request with
the committed segment before repairing a missing or damaged index for
that segment. A valid index stays untouched. Plain `CBL1` bypasses CRC
construction and leaves any existing indexes alone. For mixed snapshots,
backfill missing indexes by retrying the original batches with `CBI1`
or rebuild all indexes with the standalone indexer.

The location of a stripe is fixed by the page layout. For zero-based
page p and column c its byte offset is `80 + (p * width + c) * 2048`.
No offset table is necessary. The CRC covers the column across all pages.
It contains no min/max statistics and cannot prune pages.

## Indexed projections

Run the native `engine/column/indexer.crk` executable in a writable snapshot
directory to rebuild all indexes. It validates each complete segment,
including length, checksum and padding, before atomically replacing its
index and syncing the directory. Reserve names starting with `c` followed
by the segment ID in 16 lowercase hex digits. The indexer prints the number
of indexed segments. Publication is per segment. After interruption or a
new append, rerun it to complete coverage. The manifest and segments stay
unchanged.

Each index starts with eight little-endian u64 fields in order — magic
`0x31584343`, version 1, width, batch ID, segment ID, rows, segment checksum
and page count. Each column has one little-endian IEEE CRC32 over its
2,048-byte stripes in page order, including padding. A final little-endian
CRC32 covers the header and array. This costs 6,068 bytes at width 1,500.

Run `engine/column/selective.crk` in the same directory with the reader's
two-byte column request and EOF. It rejects 65535. For each segment it
checks the index against the manifest, verifies the segment header and size,
and reads column zero and the requested column by offset, once for column
zero alone. Only after padding and CRC checks pass does it emit the six
result fields. Missing, stale or damaged indexes cause failure.

**Integrity scope matters.** Unselected payload corruption can go undetected
by this path. Use the default reader for full verification. CRCs detect
accidental damage and offer no authentication.

The Linux [index recovery sweep](../benchmarks/test_index_crashes.py)
uses two segments and injects 34 interruptions and I/O faults around
writes, syncs and renames. The strict reader must still open the snapshot.
Each final index must be absent or byte-identical to the independent
model. The selective reader must succeed exactly when both are present.
A retry must leave two complete indexes. Process kills leave the OS
cache intact, so these checks do not simulate device power loss.

### CRC implementation

The indexed loader initializes an 8 KiB table per request and updates
the reflected IEEE CRC-32 eight bytes at a time in portable Crank. The
table is reused across stripes. It requires no special CPU instructions.
Plain loads skip table generation and CRC updates. The indexer and
selective reader retain the four-bit implementation. Split updates,
odd column counts, padding and both readers are checked against the
same on-disk bytes. CRC agreement is a correctness requirement.

## Persistent Column writer

[session.crk](../engine/column/session.crk) accepts a stream of complete
`CBL1` or `CBI1` requests. The existing header determines the exact
payload length. A successful request gets one little-endian u64 generation
after publication or exact retry. A caller can wait for that reply before
sending the next header. EOF between requests ends the session. A short
request or failure ends it with status 1. Earlier commits remain visible.

The session takes the exclusive `WRITER` marker on the first request,
validates every referenced segment and caches at most 256 descriptors.
It keeps the marker until exit. Before each subsequent request it reopens
the manifest and checks its checksum, width, count and every descriptor
against its cached state. A new segment joins the cache after publication.
An exact retry still compares every supplied byte with the original segment.

This optimization assumes cooperating writers and immutable published files.
A payload modified outside the protocol during a session can escape detection
until a strict read or writer restart. Use the single-request loader when
every append must revalidate all payloads. Both paths use the same encoder,
lock, atomic publication and sync order. Never remove a live writer's lock.

## Pinned projection server

The experimental [server](../engine/column/server.crk) uses Crank's
`core:server`. Put an indexed snapshot under `$ROOT/store`. Run on
a trusted local machine with the pinned compiler. The example grants
only a loopback listener and access to the parent directory.

```bash
../crank-lang/crank-stream --listen 127.0.0.1:0 --accept-from 127.0.0.0/8 \
  --max-connections 4 --clock --files "$ROOT" engine/column/server.crk
```

Use the assigned port printed by the launcher. Each request is a
little-endian u16 column number. Each successful reply is six
little-endian u64 values in order — rows, qualifying rows, sum, key
reads, value reads and skipped cells. The server closes the peer on
invalid input, overflow or verification failure. It retains partial inputs
and unsent replies, allows at most eight clients and processes projections
synchronously. One slow query can delay other clients. This local test
interface has no authentication or transport encryption.

The process pins a manifest and caches its column CRCs at startup. It
reserves up to 256 × 1,500 × 4 bytes for the CRCs and 8 KiB for the
slicing-by-eight table. New clients see the same pinned snapshot.
Restart to pick up appends. Keep all referenced segments immutable and
available until shutdown. Each query reopens the segment files and
checks lengths, headers and the full stripes it reads. Unselected
payload corruption requires a strict read. The server caches no row data.
