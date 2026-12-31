# Hybrid wide-row tail

The experimental [writer](../engine/hybrid/main.crk) stores up to 256
rows before exporting a full page to Column. Use a dedicated directory
on a Linux filesystem with file and directory sync. The writer, reader
and seal programs are tested with an 8 MiB Crank heap limit.

## Append and replay

Send one `CBH1` request followed by EOF. After the four magic bytes,
send width (u16), zero flags (u16), row count (u32), nonzero batch ID
(u64) and row-major u64 values. All numbers are little-endian. Width
is fixed at initialization, from 1 through 1,500. New IDs must increase.
A request contains 1–256 rows and must fit the remaining capacity.
Success returns the total committed row count in decimal followed by LF.
A byte-identical retry of any committed batch returns the current count.

The writer holds `HYBRID.WRITER`, validates the committed prefix, trims
any uncommitted suffix before appending, syncs the WAL, atomically
replaces the manifest and syncs the directory before acknowledgement.
A durable empty manifest precedes the first append. A failed first write
can therefore leave an empty store with its width already fixed.
If the writer dies, establish that it has stopped before removing a stale
marker. Reopen and retry an uncertain batch with its original bytes.
A missing manifest with a nonempty WAL is an error.

| File | Contents |
| --- | --- |
| `HYBRID.WAL` | Concatenated requests with no page padding. The maximum committed size is 3,077,120 bytes for 256 separate full-width rows. |
| `HYBRID.MANIFEST` | Eight little-endian u64 words containing magic 0x314d4843, version 1, committed bytes, width, rows, last ID, FNV-1a of the committed prefix and FNV-1a of the preceding 56 manifest bytes. |

The [reader](../engine/hybrid/reader.crk) pins the manifest, verifies
the entire prefix including batch order and dimensions, then writes
only live row-major values to stdout. A reader ignores bytes beyond the
committed length. One 1,500-column row takes 12,020 WAL bytes plus 64
manifest bytes. These lengths exclude filesystem allocation and sync costs.

## Export a full page

At 256 rows the [seal program](../engine/hybrid/seal.crk) emits one
[CBI1 request](storage.md#index-during-ingestion) using the last batch ID.
Reserve that ID in the destination and preserve the same width. For
example, with absolute paths to release binaries and two store directories,
run the following in Bash.

```bash
set -o pipefail
(cd "$HOT" && "$SEAL") | (cd "$COLD" && "$LOADER")
```

A partial page cannot be sealed. A failed handoff can be retried against
the same destination. The source remains intact even after success.
The tail applies backpressure at capacity. Automatic rotation, atomic
retirement, combined hot and cold queries and version reconciliation
remain open. Reading both copies as independent rows would double-count
the exported page. The [fault tests](../benchmarks/test_hybrid_crashes.py)
exercise process interruption and I/O failures. Device power loss remains
untested.

## Compact partial checkpoints

The [checkpoint program](../engine/hybrid/checkpoint.crk) takes an exclusive
`HYBRID.CHECKPOINT.WRITER` marker, pins a nonempty published prefix, verifies
it and transposes live values into an unpadded column-major file. It replaces
`HYBRID.CHECKPOINT` atomically, syncs the directory and prints the row count.
It can overlap appends because published WAL bytes remain immutable.

The file contains little-endian u64 magic 0x31504348 and version 1, the
64-byte source manifest, live u64 values at an eight-byte stride per row
within each column, then FNV-1a over the preceding bytes. The column stride
is eight times the live row count. The [restore program](../engine/hybrid/restore.crk)
opens one version, checks the envelope, dimensions, length and checksum
and emits the exact row-major payload. It can read a checkpoint without
the source WAL. It does not reconstruct batch identities or install a
replacement writer history.

| Rows at width 1,500 | Live bytes | Checkpoint file |
| ---: | ---: | ---: |
| 1 | 12,000 | 12,088 |
| 17 | 204,000 | 204,088 |
| 255 | 3,060,000 | 3,060,088 |
| 256 | 3,072,000 | 3,072,088 |

The WAL and manifest remain authoritative and count toward total storage.
Repeated full-prefix checkpointing rewrites prior values. The existing
full-page seal and Column segment formats remain unchanged.
See [loopback writes and interference tests](service.md).
