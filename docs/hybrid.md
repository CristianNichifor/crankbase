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

## Bounded versioned updates

The [update server](../engine/hybrid/updates.crk) is an experimental
alternative to the single-page tail for measuring a longer write stream.
It shares the loopback transport and uses a separate directory and format.
Use an existing empty `store` directory in the working directory. Grant
IPv4 loopback access only. The server is unauthenticated.

One request contains 12,020 bytes. The header has magic `CBU1`, width
1,500 (u16), zero flags (u16), row count 1 (u32), and sequence 0 (u64).
The payload contains 1,500 little-endian u64 words. The first is a key
from 0 to 63. The second is the key's version, starting at one and
advancing by one per change. A write replaces the entire value for that
key. There are no deletes.

The two-u64 response contains the assigned global sequence and the
highest committed sequence after this group. A client can retry the
latest version byte-for-byte, including after reconnect. A stale version,
gap or content conflict closes that connection. Clients must coordinate
updates to a shared key. An older version cannot establish retry identity
after a subsequent update. At 65,536 committed records a valid new update
gets sequence zero and the committed high watermark. This capacity refusal
leaves the connection available for a retry of the latest version.

The writer holds `VERSIONS.WRITER` and stages at most one update per
ready connection in a group of up to 64. `VERSIONS.WAL` contains the exact
requests with global sequences assigned in commit order. The 64-byte
`VERSIONS.MANIFEST` stores eight little-endian u64 words containing
magic 0x314d5643, format 1, committed bytes, width, record count, key
capacity, FNV-1a of the committed prefix and FNV-1a of the first 56 bytes.
Publication syncs the WAL before manifest replacement and directory sync.
The writer replays the prefix on restart and truncates any unpublished
suffix on its next append. Use the same stale-marker precautions as for
the single-page writer.

Two read-only programs run in the directory containing the WAL.

- [Current](../engine/hybrid/current.crk) validates all committed frames,
  retaining the latest frame per key. It emits complete frames for
  present keys in increasing key order.
- [Archive](../engine/hybrid/archive.crk) validates a nonempty prefix and
  streams all its payloads in sequence order on a second pass over that
  same open file. Pipe it to the indexed Column loader in a dedicated
  destination as batch 1. Check both exit codes. A full history has
  65,536 records and 786,432,000 live payload bytes. Overwritten versions
  count as historical rows in this export. The archive is a physical copy
  of history and must never be added to the current view.

The WAL remains authoritative. No automatic generation switch, history
reclamation or transactional updates across multiple keys are available.

## CBJ2 checkpoint and rotation

The experimental [CBJ2 writer](../engine/hybrid/journal_server.crk) uses
the same 64-key update protocol in a dedicated store. Its initial journal
holds 65,536 versions. Stop the writer, keep the same working directory
containing `store/` and run [rotate](../engine/hybrid/rotate.crk).
The command accepts any nonempty, fully validated first journal. Its
output is the sealed log sequence number (LSN). Rerunning the command
verifies the existing checkpoint and completes any remaining cleanup.
It does not create a second checkpoint.

1. Acquire `VERSIONS.WRITER`, scan the entire journal and sync a rotation
   intent. A second pass checks the same group boundaries and seals while
   transposing every version into 256-row pages. Row order gives the LSN.
   The first two columns retain key and version.
2. Sync the CBS1 segment, CCX1 index, successor header and staged manifest.
   Sync the directory, rename the staged file to `CBJ2.MANIFEST` and sync
   the directory again. The 64-byte CBR1 record contains eight little-endian
   u64 words. They encode magic, format, `sealed_up_to_lsn`, segment
   checksum, parent byte length, FNV-1a over the verified group headers
   and footers, group count and FNV-1a over the preceding 56 bytes.
   `JOURNAL.NEXT` starts with exactly that record.
3. Reopen through the recovery path, validate the parent if present,
   rebuild latest values from the segment and verify the index and tail.
   Only then remove the parent journal and intent and sync the directory.
   Further updates start at the next global LSN. The successor holds at
   most another 65,536 updates.

After a crash, confirm the prior process has exited before clearing a stale
writer lock. Retry an interrupted rotation with the same command. An
unpublished intent blocks ordinary opens. Corrupt or torn active groups
require intervention. A complete lost suffix cannot be detected from the
remaining journal alone. The [offline current reader](../engine/hybrid/journal_current.crk)
takes the same exclusive lock and emits the latest assigned CBU1 records
in key order. It cannot run alongside the writer. There is no automatic
migration, online checkpointing or repeated rotation in this experiment.
