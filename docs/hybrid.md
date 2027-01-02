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

For a new bounded versioned store, [updates](../engine/hybrid/updates.crk)
runs the CBJ2 writer. The insert-only server and compact tail use their
own formats. Use an existing empty `store` directory in the working
directory. Grant IPv4 loopback access only. The server is unauthenticated.
Never mix store formats. There is no automatic conversion.

| Task | New CBJ2 store | Existing CVM1 store |
| --- | --- | --- |
| Serve versioned updates | [updates](../engine/hybrid/updates.crk) | [cvm1_updates](../engine/hybrid/cvm1_updates.crk) |
| Read latest values | [current](../engine/hybrid/current.crk) | [cvm1_current](../engine/hybrid/cvm1_current.crk) |
| Export full history | [archive](../engine/hybrid/archive.crk) | [cvm1_archive](../engine/hybrid/cvm1_archive.crk) |
| Checkpoint and rotate once | [rotate](../engine/hybrid/rotate.crk) | Unsupported |

Both writers run in the parent directory of `store/`. CBJ2 readers and
rotation also run there, with the writer stopped. The CVM1 readers run
inside `store/`. A failed format check requires choosing the matching
command. Never remove store files to bypass it.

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
after a subsequent update. At 65,536 committed records in the active journal a valid new update
gets sequence zero and the committed high watermark. This capacity refusal
leaves the connection available for a retry of the latest version.

For CBJ2, follow the [checkpoint procedure](#cbj2-checkpoint-and-rotation)
before admitting further versions. A second rotation is unsupported.

### Immutable primary index

The [offline builder](../engine/hybrid/key_build.crk) indexes one immutable
ROWS snapshot of 1 through 8,192 assigned CBU1 records. It accepts up to
4,096 distinct unsigned keys. Sequences start at one in file order.
Versions start at one and increase by one per key. A bounded sorted array
holds the winners during a single streaming pass. Insertion can shift
every later entry. The 1 MiB tracked heap limit covers the native fixture,
excluding stack, process overhead and the separate Python oracle.

PRIMARY starts with CBIX0001, source row count, distinct key count and
FNV-1a of the entire source. Entries in ascending key order carry key,
version, one-based row ordinal and FNV-1a of that record. A final FNV-1a
covers all preceding index bytes. Each number is a little-endian u64.
Validation precedes replacement under PRIMARY.BUILD. A supervisor must
establish writer death before removing a stale marker. Keep ROWS immutable
throughout building and reading. Use a fresh directory per source snapshot.

The [reader](../engine/hybrid/key_read.crk) loads PRIMARY and streams ROWS
once to check every version and winner against it before serving a key.
This makes cold open linear in source bytes with an index lookup per row.
A warm miss uses binary search. Successful keys occupy a 64-slot FIFO
cache. Even a cache hit reads and verifies the selected frame. Each new
process opens cold. Checksums cover accidental corruption. The fixture
provides no authentication or authorization.

The Linux suite builds key_rows and key_index in the Hybrid binary tree.
To exercise them with the existing offline archive, save the successful
complete archive output first. In a separate empty directory run

```sh
"$out/key_rows/program" < "$archive" > ROWS &&
printf B | "$out/key_index/program" &&
python3 -c 'import struct,sys; sys.stdout.buffer.write(struct.pack("<cQQ", b"Q", 5, 5))' |
  "$out/key_index/program" > replies
```

Discard partial output after any failure. The archive has to be the
complete batch beginning at sequence one. The converter cannot identify
a standalone first batch as an incomplete history. Each lookup returns
four little-endian u64 words for version, ordinal, frame checksum and
cache hit, all zero for an absent key. The [native comparison](../benchmarks/test_key_index.py)
checks those answers against a map and the existing CBJ2 reader across
rotation and successor writes. The larger key count applies only to
immutable snapshots. Live writes and current SQL retain their limits.

### Checkpoint index and journal replay

The optional [checkpoint index](../engine/hybrid/index_snapshot.crk)
stores the latest assigned row for each of the 64 Hybrid keys. The file
`PRIMARY.live` sits beside the `store` directory. It is a derived copy of
full rows. Protect it like the store. The separate CBIX0001 archive index
and its 4,096-key limit are unchanged.

Run [indexed_current](../engine/hybrid/indexed_current.crk) offline in
the parent directory. Both operations take the existing writer lock and
pin the generations during capture. Read stdout only on a successful exit.

* Send `B` followed by EOF after at least one generation is checkpointed.
  The builder validates the contiguous published prefix, atomically
  replaces the snapshot, syncs its directory and returns its high LSN.
* Send `Q` followed by 1 through 64 little-endian u64 keys and EOF.
  The response begins with the base and current high LSNs as u64 words,
  then one 12,020-byte assigned CBU1 frame per key in request order.
  Missing keys yield zero frames. Both watermarks are inclusive.

The 40-byte header contains `CBLI0001`, generation, high LSN, history
checksum and winner count. The history checksum folds each generation
number, journal length, seal and checkpoint digest in order. All numbers
are little-endian u64. Full frames in increasing key order follow. A final
u64 checksum covers every preceding byte. These checks detect accidental
damage. They do not authenticate the file.

The [indexed query server](../engine/hybrid/indexed_query_server.crk)
requires a valid base. On open, it checks every base winner against
canonical checkpoint replay, applies later sealed PAX or journal records,
then replays the active journal. It shares the normal scoped SQL and
CBU1 writer after recovery. New writes advance the journal and in-memory
winners. The snapshot stays immutable until the next offline build.
A stale base is usable if its entire prefix still matches. A missing or
inconsistent base fails closed. The ordinary query server ignores this
file and can open independently.

This experiment still reads the checkpointed prefix on open. Skipping
that work requires a separately verified commitment to the winner set
at checkpoint publication. The shortened eight-row fixtures cover
correctness only. No faster startup or expanded key capacity is claimed.

### Bounded hot index experiment

The [hot index](../engine/hybrid/hot_index.crk) tracks one positive
version per resident u64 key. The offline [primary index](#immutable-primary-index) uses it as a slot cache.
The CBU1 protocol above still accepts keys 0 through 63.

The caller supplies the allocator and a nonzero entry limit. One buffer
holds one cell per entry, with two u64 fields for key and version and two
u32 links. One link heads a bucket and the other joins an entry chain or
the free list. The bucket head survives recycling of its associated entry.
Lookups compare full keys and return zero on a miss. A collision chain
can take linear time. Inserts, updates and retirements allocate no further
space. A full table still accepts updates to resident keys.

Publish requires an expected version of zero for an absent key or the
exact current version for a resident key. New versions must increase.
Retirement checks the observed version before recycling its entry. Once
removed, a key has no history here. The caller must enforce durability,
pin lifetime, retry identity and version continuity across eviction.

Run the reference checks from the repository root with the pinned compiler.

```sh
../crank-lang/crank test engine/hybrid/hot_index.crk --backend all --steps 50000000 --memory-limit 192KiB
```

A direct-address model checks 64, 1,024 and 4,096 sparse keys through
fill, exhaustion, updates, removal and reuse. Other fixtures cover a
single collision chain, extreme keys and a fixed arena. The test heap
budget covers metadata and test fixtures. It excludes wide row payloads,
server buffers and process overhead.

### CVM1 controls and existing stores

The CVM1 writer holds `VERSIONS.WRITER` and stages at most one update per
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

- [CVM1 current](../engine/hybrid/cvm1_current.crk) validates all committed frames,
  retaining the latest frame per key. It emits complete frames for
  present keys in increasing key order.
- [CVM1 archive](../engine/hybrid/cvm1_archive.crk) validates a nonempty prefix and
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

### Exporting CBJ2 history

Stop the writer throughout export. The archive command validates the
checkpoint, index, journal and per-key versions before emitting a CBI1
batch in LSN order. It refuses empty histories and histories larger than
65,536 rows. To export a larger rotated history, run
[journal_sealed](../engine/hybrid/journal_sealed.crk) for batch 1 and
[journal_tail](../engine/hybrid/journal_tail.crk) for batch 2.
Load each stream separately into the same empty Column destination in
that order. Check both exit codes for each pipeline. Split exports require
a published checkpoint and the tail command requires a nonempty successor.
The commands acquire the exclusive lock separately. Keep the store
unchanged between them. Overwritten rows are retained in the history.

## Online CBJ2 generations

[SQL over published Hybrid history](hybrid-sql.md)

Use a separate empty `store/` for this experiment. Run each executable
from its parent directory. The online format has a different recovery
root from the default bounded writer. There is no migration between them.

| Entry point | Behavior |
| --- | --- |
| [online](../engine/hybrid/online.crk) | Serve up to 64 CBU1 peers and switch journals every 65,536 versions. |
| [retained_online](../engine/hybrid/retained_online.crk) | Opt into the same service with a 256-generation ceiling. |
| [export_generation](../engine/hybrid/export_generation.crk) | Publish the oldest sealed generation without a manifest and try to reclaim eligible journals. |
| [pinned_current](../engine/hybrid/pinned_current.crk) | Hold a sealed snapshot and emit the latest assigned CBU1 record per present key. |

The journal named `j` plus a 16-digit hexadecimal generation number
becomes immutable at the boundary. The writer syncs the last group,
creates and syncs an empty successor, syncs its directory entry, then
replaces and syncs `ACTIVE`. A group crossing the boundary splits into
two writes. Replies wait for both. The global LSN and latest retry records
survive the switch. On startup the writer validates all referenced
generations and syncs the recovered active prefix. A full parent with an
empty successor can finish an interrupted switch. A successor beside a
partial parent prevents startup. Missing complete groups at the end of
the active file remain undetectable without an independent watermark.

The writer performs the switch synchronously. An external supervisor can
run the exporter on another CPU while the writer continues. The exporter
prints the generation it published, or zero when caught up. Invoke it
until it prints zero and again after long readers finish. Its work grows
with retained history because it checks prior generations. It holds a
single exporter lock and leaves the active journal alone.

### Publication and reader lifetime

`ACTIVE` stores a version, span, active generation, and 16 slots each for
sealed journal lengths and digests. The digest covers group headers and
footers, including the CBJ2 checksums. A generation manifest (`m`) binds
the corresponding seal to the immutable CBS1 segment (`s`) and indexed
CCX1 sidecar (`c`). Each name ends in the same generation number. Publishing
a manifest never rewrites the writer's active pointer.

The reader creates one of 64 exclusive pin files before opening `ACTIVE`.
It captures the backing file choice for each sealed generation, prints
the sealed high LSN and waits for one ASCII `R` byte on stdin. The line
announces the boundary only. Check the exit status before accepting any
output. Active updates are excluded. The writer also pins during restart.

Before reporting its boundary the reader atomically replaces its empty
pin with a checksummed 32-byte marker. Through sealed generation 128,
CPN1 stores a 128-bit absolute journal mask. For later snapshots CPN2
stores the highest sealed generation and a 64-bit mask ending at that
generation. Bit zero denotes the oldest generation in the window. Only
the newest 15 sealed journals can still lack a published checkpoint.
Narrowing fails if a selected journal would fall outside the window.
After durable manifest publication the exporter checks all 64 slots. Empty or
invalid pins protect every journal. Otherwise it can remove published
journals absent from the union of masks. Run the exporter again after
readers leave. A killed process may leave a pin or lock behind. Confirm
the owner has exited before removing the stale marker. Immutable PAX
generations stay on disk.

Through generation 16 the original pointer layout is unchanged. From
generation 17 onward, version 2 of the 296-byte pointer holds the last
15 seals in a ring. The active slot holds the retired generation count
and a cumulative checksum of those exact 64-byte manifests. Startup
rechecks that chain. A full writer waits for publication of the oldest
required checkpoint by refusing new versions with sequence zero. Exact
latest retries still work. A later submission can resume the switch.
Generation 128 is the final active span for the original writer.

### Opting into generation 129

Upgrade the exporter and readers before starting `retained_online` in
place of `online`. Both writers use the same exclusive lock. Starting
the new writer on a full generation 128 can publish generation 129 during
recovery if manifest 113 is ready. This is a one-way compatibility
boundary. Older binaries reject an active generation above 128, as do
the current standard writer entry points. An already pinned reader
keeps its original snapshot. The new exporter accepts CPN1 and CPN2
together. Old exporters treat unknown pin magic conservatively.

The extended writer stops at generation 256, or 16,777,216 versions at
the normal span. Latest retries and live reads still work when full.
The in-memory head uses 16 lengths, 16 seals and at most 240 retired
manifest checksums, totaling 2,176 bytes for those arrays. Startup
verifies the chain and saves each marker checksum. Subsequent reads of
a retired marker must match that saved checksum. Cutover timings and
the pinned reader's digest list each use up to 256 eight-byte entries.
The union of journal pins uses four 64-bit words. Immutable PAX files,
sidecars and manifests remain on disk. Recovery and export still scan
retained history, and stale pins can delay journal deletion indefinitely.

The [native churn test](../benchmarks/test_generation_churn.py) uses
eight-row spans. It checks the original limit, mixed pin formats,
restart and retries, a changed retired marker and the exact pointer
through active generation 131. Full-size operation beyond generation
128 and the terminal cutover at 256 remain unqualified.

### Live reads and paced export

Only the experimental online writer accepts a 12,020-byte `CBL1` request.
Use the normal little-endian width of 1,500 and zero all remaining bytes.
The response starts with two little-endian u64 values, record count and
published high LSN. Read that many full CBU1 records in ascending key
order. Count 65 means Busy with no body. Retry on the same connection.
One shared 769,296-byte output buffer holds a copy of the latest versions
across sealed and active data after publication. A slow receiver can
occupy this buffer while writes continue. The separate pinned reader
still provides a sealed-only view.

Run `paced_generation.crk` in place of `export_generation.crk` to limit
PAX payload writes to 96 MiB/s. It budgets each slice of at most 128 KiB
using monotonic elapsed time. Reads, metadata, kernel writeback and sync
calls remain outside that budget. Both exporters use the same lock,
validation, publication and cleanup rules.

Four opt-in exporters retain the same 96 MiB/s budget and add blocking
file syncs. The interval includes tail padding and excludes the 80-byte
header. Each worker splits slices at exact payload boundaries and counts
the sync time toward that slice's budget. All modes preserve checkpoint
bytes and the final segment, index and publication barriers.

| Exporter | Payload interval | Intermediate syncs for 750 MiB | Payload covered by final sync |
| --- | ---: | ---: | ---: |
| `sync1_generation.crk` | 1 MiB | 749 | 1 MiB |
| `sync2_generation.crk` | 2 MiB | 374 | 2 MiB |
| `sync4_generation.crk` | 4 MiB | 187 | 2 MiB |
| `sync8_generation.crk` | 8 MiB | 93 | 6 MiB |

When a segment ends exactly on an interval boundary, the final file sync
alone covers the last interval. These counts describe the calls issued by
the exporter. Physical writeback and latency depend on the host.

### Optional writeback hints

Run [writeback_generation.crk](../engine/hybrid/writeback_generation.crk)
as a separate paced exporter to request writeback of each completed
1 MiB payload interval before the final slice. The first request covers
file offsets [80, 1,048,656). A full 750 MiB export issues 749 requests
if the host accepts all hints. The final segment sync covers the entire
file, including the last interval and the header. Index sync, directory
barriers, readback and publication follow the same path as the other
exporters.

The Linux host uses `sync_file_range` with `SYNC_FILE_RANGE_WRITE`.
Submission can block. An accepted hint guarantees neither completion
nor durability. If the host reports unsupported, the exporter stops
issuing hints for this segment and continues with the final barriers.
A writeback error or a failed final sync prevents manifest publication
and journal reclamation. Retry with the sealed journal still in place.

The [Linux correctness fixture](../benchmarks/test_generations.py)
uses an eight-row generation with a full padded page. It checks the
real host call, injected acceptance, interruption, unsupported requests,
I/O errors and final barrier failure. It compares checkpoint bytes and
replays acknowledged versions after reopening. The hosted paired latency
trials still use their original exporter modes. This option has no
measured latency benefit yet.

## Sparse update trial

[delta_trial.crk](../engine/hybrid/delta_trial.crk) is a standalone
single-writer experiment. Run in a dedicated directory. It uses
`DELTA.WAL` and does not change the CBJ2 store or live server. Linux CI
builds the native executable with a 1 MiB tracked heap limit. This limit
does not measure process RSS. Each invocation replays the complete history,
bounded at 65,536 records, with a row cache for 64 keys of 1,500 u64
columns each. Missing values start at zero.

Send one request and EOF. All integers use little-endian byte order.

| Bytes | Meaning |
| --- | --- |
| 0–3 | `CDU1` |
| 4–5 | u16 key, 0 through 63 |
| 6–7 | u16 pair count, 1 through 1,498 |
| 8–15 | u64 expected current version of this key, initially zero |
| 16 onward | Strictly increasing pairs of u32 column ID and u64 replacement value, IDs 2 through 1,499 |

A successful update increments the key version and returns its assigned
global sequence and the journal high sequence as two u64 values. The
first sequence is 1. An exact retry of the latest patch for that key
returns its original assignment even after other keys advance or the
journal fills. An older version, version gap or different pair list for
the same version fails. Empty stdin exports the latest full
`CBU1` records in ascending key order. Columns 0 and 1 hold the key
and version. Require a zero process exit status before accepting output.

A record stores `CBD1`, a u32 CRC32C over the following 24 bytes, a u64
sequence, the original request and a seed-zero XXH64 of all preceding
record bytes. Replay checks the header before using the pair count, then
validates each complete record before applying its changes. The encoded
size is 40 fixed bytes plus 12 bytes per changed column.
One replacement uses 52 bytes. Replacing all 1,498 data columns uses
18,016 bytes, more than the 12,020-byte CBU1 frame. These are encoded
lengths, with no inference about device I/O, throughput or latency.

The process holds `DELTA.WRITER` through replay, acknowledgement or
export. It syncs the journal and directory before reporting a sequence,
including on retries. After a crash confirm the process has exited before
removing a stale marker. Retry an uncertain operation with the original
bytes. Export fails on a short final record. The writer only appends the
missing suffix if the entire surviving partial record matches the next
encoded prefix. A short common prefix cannot establish the caller's
original intent. A conflicting tail or corrupt complete record stops
recovery without truncation. No independent watermark protects against
loss of a complete suffix.

The [Linux oracle](../benchmarks/test_delta.py) reconstructs rows and
journal bytes independently, checks every cut of a two-pair frame and
injects 10 write and sync faults. These process-level checks are separate
from the fixed fault sweeps and cannot demonstrate power-loss behavior.

## Winner selection across two sorted runs

The [selector](../engine/hybrid/winner.crk) retains the newest version
of each key at or below a fixed committed LSN. A delete suppresses older
values. Only after resolving both sources can a predicate see a value.
The [oracle](../benchmarks/test_winner.py) exercises point, projection
and grouped COUNT(*) results over up to 8,192 input versions and 128
groups. The fixture checks column grants and row visibility. Historical
queries require retained versions. The driver consumes supplied runs
and does not open a database or advance a journal.
